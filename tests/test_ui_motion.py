"""Wheel input, streaming position, picker cancellation and image-only cards."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QWheelEvent
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

from app.ui.motion import install_smooth_scroll
from app.ui.motion_runtime import MotionPolicy
from tests.test_attachment_composer import windows, wait_for, text_file


def wheel(area, y=-120, *, pixel=0, modifiers=Qt.KeyboardModifier.NoModifier):
    event = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, pixel), QPoint(0, y),
                        Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(area.viewport(), event)


def test_wheel_accumulation_and_trackpad_interrupt_preserve_exact_position(windows):
    window = windows()
    area = QScrollArea(window)
    area.resize(300, 150)
    content = QWidget()
    content.resize(280, 2000)
    area.setWidget(content)
    area.show()
    QApplication.processEvents()
    scrolling = install_smooth_scroll(area)
    bar = area.verticalScrollBar()
    bar.setSingleStep(20)
    bar.setValue(200)
    wheel(area)
    wheel(area)
    destination = 200 + 40 * QApplication.wheelScrollLines()
    wait_for(lambda: bar.value() == destination)
    wheel(area)
    QApplication.processEvents()
    before = bar.value()
    wheel(area, pixel=-17)
    assert bar.value() == before + 17
    assert all(a.state() == a.State.Stopped for a in scrolling._animations.values())
    area.close()


def test_chat_wheel_starts_immediately_and_spreads_notches_across_frames(windows, monkeypatch):
    monkeypatch.setattr(QApplication, "wheelScrollLines", lambda: 3)
    window = windows()
    chat = window.chat
    chat.add_message("Agent", "A long reply.\n\n" * 100)
    bar = chat.verticalScrollBar()
    step = 100
    wait_for(lambda: bar.value() == bar.maximum() > 5 * step)
    start = bar.value()
    positions = []
    bar.valueChanged.connect(positions.append)
    wheel(chat, 120)
    assert start - step < bar.value() < start and not chat._follow_tail
    wait_for(lambda: not chat.smooth_scroll._timer.isActive())
    assert bar.value() == start - step
    assert len(positions) >= 2
    assert all(0 < previous - current < step for previous, current in zip(positions, positions[1:]))
    wheel(chat, 120)
    wheel(chat, 120)
    wait_for(lambda: not chat.smooth_scroll._timer.isActive())
    assert bar.value() == start - 3 * step
    for _ in range(8):
        wheel(chat, 15)
    assert bar.value() == start - 4 * step
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    wheel(chat, -480)
    assert bar.value() == start and chat._follow_tail


def test_chat_wheel_carries_speed_across_notches_and_skips_late_frames(windows, monkeypatch):
    from app.ui import motion

    window = windows()
    chat = window.chat
    chat.add_message("Agent", "A long reply.\n\n" * 100)
    bar = chat.verticalScrollBar()
    wait_for(lambda: bar.value() == bar.maximum() > 1000)
    assert window._content.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    monkeypatch.setattr(QApplication, "wheelScrollLines", lambda: 3)
    now = 0.
    monkeypatch.setattr(motion, "perf_counter", lambda: now)
    start = bar.value()
    wheel(chat, 120)
    scroll = chat.smooth_scroll
    now = .09
    scroll._advance()
    middle = bar.value()
    assert 40 < start - middle < 65
    wheel(chat, 120)
    assert bar.value() == middle
    now += .01
    scroll._advance()
    assert 5 <= middle - bar.value() <= 12
    now += .3
    scroll._advance()
    assert bar.value() == start - 200 and not scroll._timer.isActive()


def test_chat_wheel_yields_to_reversal_trackpad_and_scrollbar(windows):
    chat = windows().chat
    chat.add_message("Agent", "A long reply.\n\n" * 100)
    bar = chat.verticalScrollBar()
    wait_for(lambda: bar.maximum() > 1000)
    bar.setValue(bar.maximum() // 2)
    wheel(chat, 120)
    wheel(chat, 120)
    before = bar.value()
    wheel(chat, -120)
    assert bar.value() > before
    before = bar.value()
    wheel(chat, pixel=-17)
    assert bar.value() == before + 17 and not chat.smooth_scroll._timer.isActive()
    wheel(chat, 120)
    bar.setSliderDown(True)
    bar.setSliderPosition(200)
    bar.setSliderDown(False)
    QApplication.processEvents()
    assert bar.value() == 200 and not chat.smooth_scroll._timer.isActive()


def test_chat_wheel_clamps_to_changing_range_and_resumes_tail_follow(windows):
    chat = windows().chat
    chat.add_message("Agent", "A long reply.\n\n" * 100)
    bar = chat.verticalScrollBar()
    wait_for(lambda: bar.value() == bar.maximum() > 1000)
    chat.set_composer_clearance(300)
    previous = bar.maximum()
    wait_for(lambda: bar.maximum() > previous)
    wheel(chat, pixel=400)
    wheel(chat, -12000)
    chat.set_composer_clearance(170)
    wait_for(lambda: not chat.smooth_scroll._timer.isActive())
    assert bar.value() == bar.maximum() and chat._follow_tail
    chat.set_thinking(True)
    chat.set_stream_preview("Another streamed line.\n" * 20)
    wait_for(lambda: bar.value() == bar.maximum() > previous)
    chat.set_thinking(False)


def test_scrolling_up_during_streaming_is_not_overridden_by_queued_tail_follow(windows):
    window = windows()
    chat = window.chat
    for index in range(18):
        chat.add_message("Agent", f"Message {index}\n" + "Long synthetic paragraph. " * 30)
    QApplication.processEvents()
    bar = chat.verticalScrollBar()
    wait_for(lambda: bar.maximum() > 0 and bar.value() == bar.maximum())
    chat.set_thinking(True)  # Queues a tail-follow callback before the user scrolls.
    start = bar.value()
    wheel(chat, 120)
    chat.set_stream_preview("New streamed text " * 20)
    wait_for(lambda: not chat.smooth_scroll._timer.isActive())
    assert bar.value() < start and not chat._follow_tail
    settled = bar.value()
    chat.set_stream_preview("More streamed text " * 40)
    QApplication.processEvents()
    assert bar.value() == settled
    chat.set_thinking(False)


def test_scrolling_and_streaming_never_capture_the_transcript(windows, monkeypatch):
    window = windows()
    window._leave_intro_mode()
    chat, glass = window.chat, window.bottom_glass
    for index in range(12):
        chat.add_message("Agent", f"Message {index}\n" + "Long synthetic paragraph. " * 30)
    bar = chat.verticalScrollBar()
    wait_for(lambda: window._intro_transition is None and bar.value() == bar.maximum() > 600)
    captures = []
    grab = chat.widget().grab

    def track_capture(*args):
        captures.append(args)
        return grab(*args)

    monkeypatch.setattr(chat.widget(), "grab", track_capture)
    initial = glass._background().cacheKey()
    for streaming in (False, True, False):
        chat.set_thinking(streaming)
        before = bar.value()
        wheel(chat, pixel=150)
        if streaming:
            chat.set_stream_preview("More streamed text " * 40)
        QApplication.processEvents()
        glass.repaint()
        assert bar.value() == before - 150
        assert glass._background().cacheKey() == initial
    assert not captures


def test_scroll_reuses_markdown_geometry_until_reflow(windows, monkeypatch):
    window = windows()
    window._leave_intro_mode()
    chat = window.chat
    text = "\n".join(f"- Check `item_{i}` and its result. " + "Detail " * 12 for i in range(24))
    label = chat.add_message("Agent", text).message.label
    bar = chat.verticalScrollBar()
    wait_for(lambda: window._intro_transition is None and bar.value() == bar.maximum() > 200)
    label.setSelection(0, 5)
    selected = label.selectedText()
    label.viewport().repaint()
    original = label._inline_backgrounds
    calls = []
    monkeypatch.setattr(label, "_inline_backgrounds", lambda: calls.append(label.width()) or original())
    for _ in range(3):
        wheel(chat, pixel=40)
        QApplication.processEvents()
    assert not calls and bar.value() == bar.maximum() - 120
    window.resize(760, 600)
    wait_for(lambda: bool(calls))
    assert label._decoration_geometry() == (original(), label._bullet_markers())
    assert label.selectedText() == selected


def test_picker_cancel_and_repeated_open_leave_existing_draft_untouched(windows, tmp_path):
    window = windows()
    path = text_file(tmp_path)
    window.attachment_tray.add_paths([str(path)])
    wait_for(lambda: not window.attachment_tray.is_processing)
    original = window.attachment_tray.references
    window.input.setPlainText("Keep this draft")
    window._pick_attachments()
    first = window._attachment_picker
    window._pick_attachments()
    assert window._attachment_picker is first
    first.reject()
    assert window._attachment_picker is None
    assert window.attachment_tray.references == original
    assert window.input.toPlainText() == "Keep this draft" and window.thread is None


def test_closing_main_window_dismisses_attachment_picker(windows):
    window = windows()
    window._pick_attachments()
    dialog = window._attachment_picker
    window.close()
    assert window._attachment_picker is None and not dialog.isVisible()


def test_attached_and_pasted_images_hide_labels_but_keep_documents_and_removal(windows, tmp_path):
    from PySide6.QtCore import QMimeData
    window = windows("cloud")
    image = QImage(160, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    path = tmp_path / "photograph.png"
    assert image.save(str(path))
    window.attachment_tray.add_paths([str(path), str(text_file(tmp_path))])
    mime = QMimeData()
    mime.setImageData(image)
    window.attachment_tray.add_mime(mime)
    wait_for(lambda: not window.attachment_tray.is_processing)
    entries = list(window.attachment_tray._entries.values())
    for entry in (entries[0], entries[2]):
        assert entry["name"].isHidden() and entry["status"].isHidden()
        assert entry["card"].width() == 56 and not entry["preview"].pixmap().isNull()
        assert entry["card"].accessibleName() == entry["job"].name
    assert not entries[1]["name"].isHidden() and not entries[1]["status"].isHidden()
    entries[0]["remove"].click()
    assert window.attachment_tray.count == 2
