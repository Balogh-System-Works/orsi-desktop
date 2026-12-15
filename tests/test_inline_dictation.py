"""Exercise inline dictation on the normal Qt composer with synthetic PCM."""
from struct import pack
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from app.ui.motion_runtime import MotionPolicy
from app.voice.models import GPT_TRANSCRIBE, LIVE_MODELS
from app.voice.ptt import State
from tests.test_attachment_composer import saved_picture, text_file, wait_for, windows
from tests.test_live_voice import live_media
from tests.test_ptt_ui import Microphone


PCM = pack("<800h", *([5000] * 800))


@pytest.fixture
def dictation(windows, monkeypatch):
    window = windows("cloud", enabled=True)
    model = window.voice_settings_page.model
    model.setCurrentIndex(model.findData(GPT_TRANSCRIBE))
    assert window.service.voice_settings.current.model == GPT_TRANSCRIBE
    mic = Microphone()
    monkeypatch.setattr(window._ptt, "microphone", mic)
    mic.audio.connect(window._ptt._audio)
    mic.failed.connect(window._ptt._capture_error)
    api = SimpleNamespace(uploads=[], result="Jó estét!", started=Event(), release=Event(), revision=1)
    api.release.set()

    def transcribe(wav, *, cancellation):
        api.uploads.append(wav)
        api.token = cancellation
        api.started.set()
        assert api.release.wait(5)
        if isinstance(api.result, Exception):
            raise api.result
        return api.result

    window.inference.cloud = SimpleNamespace(mode="cloud", processing_recipient=lambda: api.revision,
                                             transcribe_voice=transcribe)
    yield window, mic, api
    api.release.set()


def geometry(window):
    controls = (window.composer, window.input, window.add_placeholder, window.folder_placeholder,
                window.microphone_placeholder, window.send)
    assert all(w.isVisible() and w.isEnabled() for w in controls)
    return [(w.mapTo(window, QPoint()), w.size()) for w in controls]


def test_dictation_selection_survives_settings_reload(tmp_path):
    from app.settings.voice import VoiceSettings
    from app.state.storage import JsonStore

    store = JsonStore(tmp_path / "voice.json")
    VoiceSettings(store).select(model=GPT_TRANSCRIBE)
    assert VoiceSettings(store).current.model == GPT_TRANSCRIBE


@pytest.mark.parametrize("draft", ["", "Notes:", "Line one\nLine two\n", "a long draft " * 120])
def test_stop_preserves_composer_and_appends_editable_text(dictation, draft):
    window, mic, api = dictation
    editor = window.input
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor.setPlainText(draft)
    QApplication.processEvents()
    before = geometry(window)
    button = window.microphone_placeholder
    button.click()
    QApplication.processEvents()
    assert geometry(window) == before and button._theme_icon_action == "stop"
    assert editor.waveform.reveal.state() == editor.waveform.reveal.State.Stopped
    assert window.input is editor and editor.isReadOnly() and editor.toPlainText() == draft
    assert not window._voice_view_active and window._live_voice is None
    assert not window._voice_row.isVisible() and not window.voice_exit.isVisible()
    mic.audio.emit(PCM)
    assert not api.uploads
    api.release.clear()
    button.click()
    wait_for(api.started.is_set)
    assert not mic.active and not editor.waveform.timer.isActive()
    assert editor.isReadOnly() and geometry(window) == before
    window.send.click()
    button.click()
    api.release.set()
    wait_for(lambda: not editor.isReadOnly())
    assert button._theme_icon_action == "microphone" and editor.waveform.samples is None
    assert len(api.uploads) == mic.starts == 1
    assert editor.toPlainText() == draft + (" " if draft and not draft[-1].isspace() else "") + api.result
    assert not window.service.inference.requests
    editor.undo()
    assert editor.toPlainText() == draft


@pytest.mark.parametrize("stop_first", [False, True], ids=["recording", "editable"])
@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter], ids=["return", "keypad"])
def test_enter_sends_dictation_without_clicking_the_editor(dictation, key, stop_first):
    window, mic, api = dictation
    button = window.microphone_placeholder
    window.input.setPlainText("Notes:")
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    mic.audio.emit(PCM)
    expected = "Notes: " + api.result
    if stop_first:
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        wait_for(lambda: window.input.toPlainText() == expected)
        assert not window.service.inference.requests
    else:
        api.release.clear()
    # Route through the focused control, as a real keyboard does.
    assert QApplication.focusWidget() is window.input
    QTest.keyClick(window.windowHandle(), key, Qt.KeyboardModifier.ShiftModifier)
    if stop_first:
        assert window.input.toPlainText() == expected + "\n"
        QTest.keyClicks(window.input, "Edited")
        expected += "\nEdited"
    else:
        assert mic.active and not api.uploads
    QTest.keyClick(window.windowHandle(), key)
    if not stop_first:
        wait_for(api.started.is_set)
        QTest.keyClick(window.windowHandle(), key)
        assert not window.service.inference.requests and not mic.active
        api.release.set()
    wait_for(lambda: window.thread is None and bool(window.service.inference.requests))
    assert len(api.uploads) == len(window.service.inference.requests) == 1
    assert window.service.store.messages()[0]["content"] == expected


def test_dictation_and_reply_stop_render_identically(dictation):
    window, mic, _ = dictation
    button = window.microphone_placeholder
    original_size = button.iconSize()

    def appearances(control):
        QTest.mouseMove(window.input.viewport())
        normal = control.grab().toImage()
        QTest.mouseMove(control, control.rect().center())
        hover = control.grab().toImage()
        control.setDown(True)
        pressed = control.grab().toImage()
        control.setDown(False)
        return normal, hover, pressed

    window._set_busy(True)
    reply = appearances(window.stop)
    window._set_busy(False)
    button.click()
    assert button.size() == window.stop.size()
    assert button.iconSize() == window.stop.iconSize()
    assert appearances(button) == reply
    assert button.accessibleName() == "Stop dictation"
    mic.audio.emit(PCM)
    button.click()
    wait_for(lambda: not window.input.isReadOnly())
    assert button.iconSize() == original_size
    assert button._theme_icon_action == "microphone"


def test_stop_hover_matches_attachment_button(dictation):
    window, _, _ = dictation
    stop = window.microphone_placeholder
    stop.click()
    add = window.add_placeholder

    def background(button):
        return button.grab().toImage().pixelColor(button.width() // 2, 4)

    QTest.mouseMove(add, add.rect().center())
    hover, normal = background(add), background(stop)
    assert hover != normal
    QTest.mouseMove(stop, stop.rect().center())
    assert background(stop) == hover and background(add) == normal


def test_dots_reveal_from_right_while_first_audio_is_captured(dictation):
    window, mic, api = dictation
    window.motion_controller.use_policy(MotionPolicy(speed=0.5))
    button = window.microphone_placeholder
    button.click()
    wave = window.input.waveform
    reveal = wave.reveal
    assert reveal.duration() == 560 and reveal.state() == reveal.State.Running
    reveal.pause()
    viewport = window.input.viewport()
    blank = viewport.grab().toImage()
    mic.audio.emit(PCM)
    wave.advance()
    bar = wave.samples[-1]
    assert bar > 0 and not api.uploads
    reveal.setCurrentTime(reveal.duration() // 2)
    halfway = viewport.grab().toImage()
    reveal.setCurrentTime(reveal.duration())
    full = viewport.grab().toImage()
    third = blank.width() // 3
    left = (0, 0, third, blank.height())
    right = (2 * third, 0, third - 2 * wave.spacing, blank.height())
    assert blank.copy(*left) == halfway.copy(*left) != full.copy(*left)
    assert blank.copy(*right) != halfway.copy(*right) == full.copy(*right)
    assert wave.samples[-1] == bar and wave.timer.isActive()
    button.click()
    wait_for(lambda: not window.input.isReadOnly())
    assert len(api.uploads) == 1 and window.input.toPlainText() == api.result
    button.click()
    assert reveal.state() == reveal.State.Running
    button.click()
    assert reveal.state() == reveal.State.Stopped and not wave.timer.isActive()


def test_fixed_samples_scroll_left_through_silence(dictation):
    window, mic, _ = dictation
    window.microphone_placeholder.click()
    wave = window.input.waveform
    count = len(wave.samples)
    assert count == window.input.viewport().width() // wave.spacing
    assert wave.timer.isActive() and count > 100 and not any(wave.samples)
    mic.audio.emit(PCM)
    wave.advance()
    bar = wave.samples[-1]
    assert bar > 0 and not any(list(wave.samples)[:-1])
    mic.audio.emit(bytes(len(PCM)))
    wave.advance()
    assert wave.samples[-2] == bar and wave.samples[-1] == 0
    wait_for(lambda: wave.samples[-2] == 0)
    assert bar in wave.samples and wave.samples[-1] == 0
    for _ in range(count):
        wave.advance()
    assert len(wave.samples) == count and not any(wave.samples)
    window.close()
    assert not mic.active and not wave.timer.isActive()


@pytest.mark.parametrize("model", LIVE_MODELS)
def test_switch_back_to_live_routes_the_same_button_to_live(dictation, live_media, model):
    window, mic, api = dictation
    button = window.microphone_placeholder
    button.click()
    mic.audio.emit(PCM)
    button.click()
    wait_for(lambda: not window.input.isReadOnly())
    opened = []

    def connect(wire, selected):
        opened.append(selected)
        wire.ready = True
        wire.started.emit()

    window.inference.cloud.open_live_voice = connect
    window.inference.cloud.active_model = "gpt-6.1-sol"
    selector = window.voice_settings_page.model
    selector.setCurrentIndex(selector.findData(model))
    button.click()
    assert opened == [model] and window._live_voice.connected and window._voice_view_active
    assert window.input.waveform.samples is None and not mic.active and mic.starts == 1
    assert len(api.uploads) == 1 and not window.service.inference.requests
    window._close_voice_view()
    assert window.input.toPlainText() == api.result


def test_missing_credentials_do_not_open_a_dialog_or_record(dictation, monkeypatch):
    window, mic, api = dictation
    window.inference.cloud_has_api_key = False
    monkeypatch.setattr(window, "_ensure_cloud_ready", lambda: pytest.fail("unexpected credential prompt"))
    window.microphone_placeholder.click()
    assert window.attachment_hint.isVisible() and not window.input.isReadOnly()
    assert not mic.starts and not api.uploads and not window.input.waveform.timer.isActive()


def test_restricted_local_blocks_saved_cloud_selection(dictation, monkeypatch):
    window, mic, api = dictation
    monkeypatch.setattr("app.security.confidentiality.restricted_local", lambda: True)
    window.microphone_placeholder.click()
    assert window.attachment_hint.isVisible() and not window.input.isReadOnly()
    assert not mic.starts and not api.uploads and not window._voice_view_active


def test_image_reply_cannot_finish_an_active_recording(dictation):
    window, mic, api = dictation
    ref = saved_picture(window)
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window._open_image_viewer((ref,), 0)
    viewer = window._image_viewer
    wait_for(lambda: ref.id in viewer.loader._images)
    viewer.prompt.setPlainText("Separate reply")
    viewer.send.click()
    assert "has a draft" in viewer.status.text()
    assert mic.active and not api.uploads and not window.input.toPlainText()
    assert not window.service.inference.requests and not window.attachment_tray.count
    viewer.reject()


@pytest.mark.parametrize("reduced", [False, True])
def test_send_paints_processing_before_drain_and_ignores_reentrant_stop(dictation, monkeypatch, reduced):
    from app.ui.status import ThinkingDots

    window, mic, api = dictation
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=reduced))
    wave = window.input.waveform
    painted = []
    drains = []
    paint = ThinkingDots.paintEvent
    stop = mic.stop

    def observe(widget, event):
        paint(widget, event)
        if widget is wave.thinking:
            painted.append(True)

    def drain(*, flush=False):
        if flush:
            drains.append(bool(painted))
            if len(drains) == 1:
                window.microphone_placeholder.click()
                window.send.click()
        return stop(flush=flush)

    monkeypatch.setattr(ThinkingDots, "paintEvent", observe)
    monkeypatch.setattr(mic, "stop", drain)
    api.release.clear()
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    QApplication.processEvents()
    window.send.click()
    assert drains == [True] and not mic.active
    assert wave.thinking.isVisible() and wave.thinking.is_running == (not reduced)
    assert not wave.timer.isActive() and wave.reveal.state() == wave.reveal.State.Stopped
    wait_for(api.started.is_set)
    assert window._ptt.state is State.FINALIZING and not window.service.inference.requests
    api.release.set()
    wait_for(lambda: window.thread is None and bool(window.service.inference.requests))
    assert len(api.uploads) == len(window.service.inference.requests) == 1
    assert wave.thinking.isHidden() and not wave.thinking.is_running


def test_send_uses_current_folder_and_attachment_once(dictation, tmp_path, monkeypatch):
    window, mic, api = dictation
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window.folder_placeholder.click()
    dialog = window._directory_picker
    monkeypatch.setattr(dialog, "selectedFiles", lambda: [str(tmp_path)])
    dialog.done(QFileDialog.DialogCode.Accepted)
    assert mic.active and window.service.selected_directory == tmp_path
    path = text_file(tmp_path)
    window.add_placeholder.click()
    dialog = window._attachment_picker
    monkeypatch.setattr(dialog, "selectedFiles", lambda: [str(path)])
    dialog.done(QFileDialog.DialogCode.Accepted)
    wait_for(lambda: not window.attachment_tray.is_processing)
    assert mic.active and window.attachment_tray.count == 1
    api.release.clear()
    window.send.click()
    wait_for(api.started.is_set)
    window.send.click()
    window.microphone_placeholder.click()
    assert not window.service.inference.requests and not mic.active
    api.release.set()
    wait_for(lambda: window.thread is None and bool(window.service.inference.requests))
    assert len(api.uploads) == len(window.service.inference.requests) == 1
    message = window.service.inference.requests[0][-1]
    assert message["content"] == api.result and len(message["attachments"]) == 1
    assert window.service.selected_directory == tmp_path
    assert not window.input.toPlainText() and not window._voice_view_active


def test_send_waits_for_pending_attachment_on_first_message(dictation, tmp_path, monkeypatch):
    from app.conversation import cloud_attachments

    window, mic, api = dictation
    prepare = cloud_attachments.prepare_cloud_attachment
    release = Event()

    def delayed(*args, **kwargs):
        assert release.wait(5)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(cloud_attachments, "prepare_cloud_attachment", delayed)
    window.create_new_session()
    window.input.setPlainText("Notes:")
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window.attachment_tray.add_paths([text_file(tmp_path)])
    try:
        window.send.click()
        wait_for(lambda: window._ptt.state is State.IDLE)
        assert not window.service.inference.requests and not mic.active
        window.send.click()
    finally:
        release.set()
    wait_for(lambda: window.thread is None and bool(window.service.inference.requests))
    assert len(api.uploads) == len(window.service.inference.requests) == 1
    message = window.service.inference.requests[0][-1]
    assert message["content"] == "Notes: " + api.result and len(message["attachments"]) == 1


@pytest.mark.parametrize("failure", ["start", "disconnect", "silent", "empty", "upload", "recipient"])
def test_failure_never_submits_or_loses_draft(dictation, tmp_path, failure):
    window, mic, api = dictation
    window._select_directory(tmp_path)
    window.input.setPlainText("Original")
    window.attachment_tray.add_paths([text_file(tmp_path)])
    wait_for(lambda: not window.attachment_tray.is_processing)
    refs = window.attachment_tray.references
    assert refs
    mic.missing = failure == "start"
    window.microphone_placeholder.click()
    if failure == "disconnect":
        mic.failed.emit("Disconnected")
    elif failure != "start":
        mic.audio.emit(bytes(len(PCM)) if failure == "silent" else PCM)
        if failure == "empty":
            api.result = ""
        if failure == "upload":
            api.result = RuntimeError("private diagnostic")
        if failure == "recipient":
            api.revision += 1
        window.send.click()
    wait_for(lambda: window._dictation is None)
    assert window.input.toPlainText() == "Original" and not window.input.isReadOnly()
    assert window.attachment_tray.references == refs and window.service.selected_directory == tmp_path
    assert window.attachment_hint.isVisible() and "private diagnostic" not in window.attachment_hint.toolTip()
    assert not mic.active and not window.input.waveform.timer.isActive()
    assert window.input.waveform.thinking.isHidden()
    assert len(api.uploads) == int(failure in ("empty", "upload"))
    assert not window.service.inference.requests


def test_new_conversation_discards_late_submission(dictation):
    window, mic, api = dictation
    api.release.clear()
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window.send.click()
    wait_for(api.started.is_set)
    window.create_new_session()
    assert api.token.is_cancelled and not mic.active and not window.input.isReadOnly()
    window.input.setPlainText("Other draft")
    api.release.set()
    window._ptt.executor.submit(lambda: None).result(timeout=3)
    QApplication.processEvents()
    assert window.input.toPlainText() == "Other draft" and not window.service.inference.requests


def test_connection_change_discards_in_flight_response(dictation):
    window, mic, api = dictation
    api.release.clear()
    window.input.setPlainText("Original")
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window.send.click()
    wait_for(api.started.is_set)
    api.revision += 1
    api.release.set()
    wait_for(lambda: not window.input.isReadOnly())
    assert window.input.toPlainText() == "Original" and window.attachment_hint.isVisible()
    assert not window.service.inference.requests


@pytest.mark.parametrize("reduced", [True, False])
def test_stop_grows_like_paste_then_sends_combined_draft(dictation, reduced):
    window, mic, api = dictation
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=reduced))
    draft = "Please check"
    api.result = "long, wrapped dictation " * 80
    combined = draft + " " + api.result.strip()
    window.input.insertPlainText(combined)
    wait_for(lambda: window._draft_animation.state() == window._draft_animation.State.Stopped)
    expected = geometry(window)
    window.input.setPlainText(draft)
    wait_for(lambda: window.composer.height() == 110)
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window.microphone_placeholder.click()
    wait_for(lambda: window._ptt.state is State.IDLE and geometry(window) == expected)
    assert window.composer.height() == 220 and window.input.toPlainText() == combined
    api.result = "and this."
    window.microphone_placeholder.click()
    mic.audio.emit(PCM)
    window.send.click()
    wait_for(lambda: window.thread is None and bool(window.service.inference.requests))
    assert window.service.store.messages()[0]["content"] == combined + " and this."
