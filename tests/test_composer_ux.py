"""Keyboard and layout regressions using the actual chat editor and synthetic replies."""
import pytest

from tests.test_attachment_composer import wait_for, windows
from tests.test_ui_motion import wheel
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QInputMethodEvent, QMouseEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.state.storage import JsonStore
from app.ui.main_window import MainWindow
from app.ui.motion_runtime import MotionPolicy


CHECK = "Please verify the backup restore path."
CHOICE = "You still need to choose between cloud storage and local backups."
VERIFY = "How can I test the backup restore path?"
COMPARE = "Help me choose between cloud storage and local backups."


def predictions(window, monkeypatch, *values):
    import json
    prompts = iter(values)

    def project(messages, *, cancellation):
        cancellation.raise_if_cancelled()
        return json.dumps({"suggestion": next(prompts)})

    monkeypatch.setattr(window.service.inference, "project_follow_up", project, raising=False)


def test_list_keys_wrap_undo_and_markdown_submission(windows):
    window = windows()
    editor = window.input
    QTest.keyClicks(editor, "Mid-sentence - text")
    assert editor.document().firstBlock().blockFormat().leftMargin() == 0
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClicks(editor, "  - ")
    assert editor.textCursor().blockFormat().leftMargin() > 0
    editor.undo()
    assert editor.toPlainText().endswith("  -") and not editor.textCursor().blockFormat().leftMargin()
    editor.redo()
    words = "word " * 40 + "end"
    editor.insertPlainText(words)
    layout = editor.textCursor().block().layout()
    assert layout.lineCount() > 1
    assert abs(layout.lineAt(0).cursorToX(4)[0] - layout.lineAt(1).x()) < 1
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert editor.toPlainText().endswith("\n  - ") and window.thread is None
    QTest.keyClicks(editor, "next")
    for _ in range(4):
        QTest.keyClick(editor, Qt.Key.Key_Left)
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor.toPlainText().endswith("\nnext") and not editor.textCursor().blockFormat().leftMargin()
    editor.undo()
    editor.moveCursor(QTextCursor.MoveOperation.End)
    expected = f"Mid-sentence - text\n  - {words}\n  - next"
    editor.selectAll()
    editor.copy()
    assert QApplication.clipboard().text() == expected
    editor.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert editor.toPlainText() == expected + "\n" and not editor.textCursor().blockFormat().leftMargin()
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None)
    assert window.service.store.messages()[0]["content"] == expected
    wait_for(lambda: window.composer.height() == 110 and window.input.height() == 41)


def test_shift_enter_continues_and_exits_indented_list(windows):
    window = windows()
    editor = window.input
    shift = Qt.KeyboardModifier.ShiftModifier
    QTest.keyClicks(editor, "first")
    QTest.keyClick(editor, Qt.Key.Key_Return, shift)
    QTest.keyClicks(editor, "  - one")
    QTest.keyClick(editor, Qt.Key.Key_Return, shift)
    assert editor.toPlainText() == "first\n  - one\n  - "
    assert editor.textCursor().positionInBlock() == 4 and editor.textCursor().blockFormat().leftMargin()
    QTest.keyClick(editor, Qt.Key.Key_Return, shift)
    assert editor.toPlainText() == "first\n  - one\n"
    assert not editor.textCursor().blockFormat().leftMargin() and window.thread is None


def test_draft_motion_retargets_and_obeys_global_policy(windows):
    window = windows()
    editor = window.input
    animation = window._draft_animation
    normal = animation.duration()
    editor.setPlainText("line\n" * 20)
    animation.setCurrentTime(normal // 3)
    mid = window.composer.height()
    assert 110 < mid < 220 and editor.height() == mid - 69
    window.motion_controller.use_policy(MotionPolicy(speed=2))
    assert animation.duration() == normal // 2 and window.composer.height() == mid
    editor.clear()
    assert window.composer.height() == mid
    animation.setCurrentTime(animation.duration() // 3)
    assert 110 < window.composer.height() < mid
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    assert window.composer.height() == 110
    editor.setPlainText("line\n" * 20)
    assert window.composer.height() == 220
    editor.clear()
    assert window.composer.height() == 110
    window.motion_controller.use_policy(MotionPolicy())
    editor.setPlainText("line\n" * 20)
    wait_for(lambda: window.composer.height() == 220)
    window.submit()
    assert window.composer.height() > 110
    wait_for(lambda: window.thread is None and window._intro_transition is None)
    assert window.composer.height() == 110 and window.composer.geometry() == window._composer_target_geometry()


def test_prefix_edits_and_keyboard_send_inside_list(windows):
    window = windows()
    editor = window.input
    editor.setPlainText("x- example")
    QTest.keyClick(editor, Qt.Key.Key_Delete)
    assert editor.textCursor().blockFormat().leftMargin() > 0
    editor.undo()
    assert editor.toPlainText() == "x- example" and not editor.textCursor().blockFormat().leftMargin()
    editor.redo()
    editor.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    wait_for(lambda: window.thread is None)
    assert window.service.store.messages()[0]["content"] == "- example"


def test_long_paste_scroll_clear_and_reading_position(windows):
    window = windows()
    window.resize(760, 600)
    window._leave_intro_mode()
    chat, editor = window.chat, window.input
    for index in range(12):
        chat.add_message("Agent", f"Message {index}\n" + "Synthetic paragraph. " * 20)
    bar = chat.verticalScrollBar()
    wait_for(lambda: window._intro_transition is None and bar.value() == bar.maximum() > 0)
    baseline = bar.maximum()
    editor.setPlainText("first\nsecond")
    wait_for(lambda: 110 < window.composer.height() < 220 and bar.maximum() > baseline)
    assert bar.value() == bar.maximum()
    editor.selectAll()
    pasted = "\n".join(f"- line {index}" for index in range(500))
    QApplication.clipboard().setText(pasted)
    editor.paste()
    wait_for(lambda: window.composer.height() == 220 and editor.verticalScrollBar().isVisible())
    assert editor.toPlainText() == pasted and editor.verticalScrollBar().maximum() > 0
    assert editor.viewport().rect().intersects(editor.cursorRect())
    wait_for(lambda: bar.value() == bar.maximum() == baseline + 110)
    assert chat._message_rows[-1].mapTo(window, chat._message_rows[-1].rect().bottomLeft()).y() < (
        window.composer.mapTo(window, window.composer.rect().topLeft()).y())
    wheel(chat, pixel=300)
    wait_for(lambda: bar.value() < baseline and not chat._follow_tail)
    reading = bar.value()
    editor.undo()
    wait_for(lambda: bar.maximum() < baseline + 110)
    assert editor.toPlainText() == "first\nsecond" and bar.value() == reading
    editor.redo()
    wait_for(lambda: bar.maximum() == baseline + 110)
    assert editor.toPlainText() == pasted and bar.value() == reading
    editor.clear()
    wait_for(lambda: bar.maximum() == baseline)
    assert bar.value() == reading and window.composer.height() == 110


def wrapped_prompt(editor, lines):
    # Fit by measured glyph width, allowing for the block margins and word wrapping.
    width = editor.viewport().width() - 2 * editor.document().documentMargin()
    metrics = editor.fontMetrics()
    return ("test " * int((lines - .5) * width / metrics.horizontalAdvance("test "))).strip()


@pytest.mark.parametrize("lines", [1, 2, 3])
def test_suggestion_matches_wrapped_draft_without_editing(windows, lines):
    window = windows()
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor = window.input
    default = window.composer.height()
    assert default == 110 and editor.height() == 41
    prompt = wrapped_prompt(editor, lines)
    editor.suggest_follow_up(prompt)
    document = editor.document()
    assert document.isEmpty() and not document.isUndoAvailable()
    assert document.firstBlock().layout().lineCount() == lines
    # The compact editor intentionally omits a pixel of bottom margin.
    block = document.firstBlock().layout()
    assert block.position().y() + block.boundingRect().height() <= editor.viewport().height()
    height = window.composer.height()
    assert (height == default if lines == 1 else default < height < 220)
    assert window._draft_animation.state() == window._draft_animation.State.Stopped
    sizes = []
    document.documentLayout().documentSizeChanged.connect(sizes.append)
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == prompt and window.composer.height() == height
    assert not sizes  # No intermediate shrink or extra layout on acceptance.
    editor.undo()
    assert document.isEmpty() and editor._suggestion == prompt and window.composer.height() == height
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert window.composer.height() == default


def test_suggestion_overflow_scroll_and_replacement(windows):
    window = windows()
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor = window.input
    prompt = wrapped_prompt(editor, 14)
    editor.suggest_follow_up(prompt)
    bar = editor.verticalScrollBar()
    wait_for(lambda: bar.isVisible() and bar.maximum() > 0)
    assert window.composer.height() == 220 and bar.value() == 0
    wheel(editor)
    wait_for(lambda: bar.value() > 0)
    bar.setValue(bar.maximum())
    assert editor.document().size().height() - bar.value() <= editor.viewport().height()
    assert editor.toPlainText() == ""
    editor.suggest_follow_up("Short question?")
    wait_for(lambda: not bar.isVisible())
    assert bar.value() == 0 and window.composer.height() == 110
    assert editor.placeholderText() == "Short question?"
    editor.suggest_follow_up(prompt)
    wait_for(lambda: bar.isVisible())
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == prompt and window.composer.height() == 220
    assert editor.viewport().rect().intersects(editor.cursorRect())


def test_suggestion_animation_accept_retarget_and_submit(windows):
    window = windows()
    editor = window.input
    animation = window._draft_animation
    prompt = wrapped_prompt(editor, 3)
    editor.suggest_follow_up(prompt)
    assert animation.state() == animation.State.Running
    animation.setCurrentTime(animation.duration() // 3)
    mid = window.composer.height()
    assert 110 < mid < 110 + animation.endValue()
    elapsed = animation.currentTime()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert animation.currentTime() == elapsed and window.composer.height() == mid
    wait_for(lambda: animation.state() == animation.State.Stopped)
    assert editor.toPlainText() == prompt and window.composer.height() > mid
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None and window._intro_transition is None)
    assert window.service.store.messages()[0]["content"] == prompt and window.composer.height() == 110
    editor.suggest_follow_up(prompt)
    animation.setCurrentTime(animation.duration() // 3)
    mid = window.composer.height()
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert window.composer.height() == mid and animation.endValue() == 0
    wait_for(lambda: window.composer.height() == 110)


def test_tab_hint_follows_the_suggestion_and_yields_to_text(windows):
    window = windows()
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor = window.input
    editor.suggest_follow_up(VERIFY)
    rect, _ = editor._tab_hint_rect()
    line = editor.document().firstBlock().layout().lineAt(0).naturalTextRect()
    assert rect.left() > line.right() and editor.viewport().rect().contains(rect.toAlignedRect())
    # A full last line leaves no room, and the hint never moves the text.
    room = editor.viewport().width() - 2 * editor.document().documentMargin()
    editor.suggest_follow_up("W" * int(room / editor.fontMetrics().horizontalAdvance("W")))
    assert editor._tab_hint_rect() is None and window.composer.height() == 110


def drag(editor, start, end):
    """A click whose pointer moves slightly before the button is released."""
    viewport = editor.viewport()
    for kind, point, buttons in (
        (QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseMove, end, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton),
    ):
        button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton
        QApplication.sendEvent(viewport, QMouseEvent(
            kind, QPointF(point), QPointF(viewport.mapToGlobal(point)), button, buttons,
            Qt.KeyboardModifier.NoModifier))


def test_suggestion_survives_clicking_in_and_away(windows):
    window = windows()
    editor = window.input
    editor.suggest_follow_up(VERIFY)
    viewport = editor.viewport()
    for click in (
        lambda: QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(60, 15)),
        lambda: QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(viewport.width() - 5, 15)),
        lambda: QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(60, 15)),
        lambda: drag(editor, QPoint(60, 15), QPoint(90, 16)),
    ):
        click()
        editor.setFocus()
        QApplication.processEvents()
        editor.clearFocus()
        QTest.mouseClick(window.chat, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert editor._suggestion == editor.placeholderText() == VERIFY
        assert editor.document().firstBlock().layout().preeditAreaText() == VERIFY
        assert editor.document().isEmpty()
    # Selecting by mouse still works in a real draft.
    QTest.keyClicks(editor, "draft")
    QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(20, 15))
    assert editor.textCursor().selectedText() == "draft"


def test_suggestion_returns_when_the_draft_is_deleted(windows):
    window = windows()
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor = window.input
    default = editor.placeholderText()
    prompt = wrapped_prompt(editor, 3)
    editor.suggest_follow_up(prompt)
    height = window.composer.height()
    for remove in (
        lambda: [QTest.keyClick(editor, Qt.Key.Key_Backspace) for _ in range(3)],
        lambda: (editor.selectAll(), QTest.keyClick(editor, Qt.Key.Key_Delete)),
        lambda: (editor.selectAll(), editor.cut()),
    ):
        QTest.keyClicks(editor, "New")
        assert editor.placeholderText() == default and window.composer.height() == 110
        remove()
        assert editor._suggestion == editor.placeholderText() == prompt and window.composer.height() == height
    # An accepted suggestion returns too, and an abandoned composition does not lose it.
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    editor.selectAll()
    QTest.keyClick(editor, Qt.Key.Key_Delete)
    assert editor._suggestion == prompt
    QApplication.sendEvent(editor, QInputMethodEvent("abc", []))
    assert not editor._suggestion and editor.document().firstBlock().layout().preeditAreaText() == "abc"
    QApplication.sendEvent(editor, QInputMethodEvent("", []))
    assert editor._suggestion == prompt
    # Escape dismisses it for good.
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    QTest.keyClicks(editor, "x")
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert not editor._suggestion and editor.placeholderText() == default


def test_suggestion_ready_during_a_draft_waits_until_it_is_deleted(windows, monkeypatch):
    from threading import Event

    window = windows(mode="cloud")
    editor = window.input
    started, release = Event(), Event()

    def delayed(messages, *, cancellation):
        started.set()
        release.wait(5)
        return '{"suggestion":"How do I test the restore?"}'

    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CHECK)
    monkeypatch.setattr(window.service.inference, "project_follow_up", delayed, raising=False)
    editor.setPlainText("Review the backup")
    window.submit()
    wait_for(started.is_set)
    QTest.keyClicks(editor, "x")
    release.set()
    wait_for(lambda: editor._pending_follow_up is None)
    assert editor.toPlainText() == "x" and not editor._suggestion
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor.placeholderText() == "How do I test the restore?"


def test_suggestion_typing_paste_and_input_method(windows):
    window = windows()
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor = window.input
    prompt = wrapped_prompt(editor, 3)
    editor.suggest_follow_up(prompt)
    QTest.keyClicks(editor, "New")
    assert editor.toPlainText() == "New" and window.composer.height() == 110
    editor.clear()
    editor.suggest_follow_up(prompt)
    QApplication.clipboard().setText("- first\n- second")
    editor.paste()
    assert editor.toPlainText() == "- first\n- second"
    assert editor.document().firstBlock().blockFormat().leftMargin() > 0
    assert 110 < window.composer.height() < 220
    editor.clear()
    editor.suggest_follow_up(prompt)
    QApplication.sendEvent(editor, QInputMethodEvent("abc", []))
    editor.suggest_follow_up(prompt)
    assert editor.document().firstBlock().layout().preeditAreaText() == "abc"
    assert window.composer.height() == 110 and editor.placeholderText() != prompt


def test_suggestion_reflows_with_window_width(windows):
    window = windows()
    window.motion_controller.use_policy(MotionPolicy(reduced_motion=True))
    editor = window.input
    wide = editor.viewport().width()
    window.resize(760, 600)
    wait_for(lambda: editor.viewport().width() < wide)
    width = (wide + editor.viewport().width()) / 2 - 2 * editor.document().documentMargin()
    prompt = "W" * int(width / editor.fontMetrics().horizontalAdvance("W"))
    editor.suggest_follow_up(prompt)
    assert window.composer.height() > 110
    window.resize(1280, 800)
    wait_for(lambda: editor.viewport().width() == wide)
    assert window.composer.height() == 110
    window.resize(760, 600)
    wait_for(lambda: window.composer.height() > 110)
    assert editor.placeholderText() == prompt and editor.document().isEmpty()


def test_suggestion_new_chat_collapses_once(windows):
    window = windows()
    window._leave_intro_mode()
    wait_for(lambda: window._intro_transition is None)
    editor = window.input
    editor.suggest_follow_up(wrapped_prompt(editor, 3))
    wait_for(lambda: window._draft_animation.state() == window._draft_animation.State.Stopped)
    before = window.composer.height()
    assert before > 110
    window.create_new_session()
    assert window.composer.height() == before and not editor._suggestion
    wait_for(lambda: window._intro_transition is None and window.composer.height() == 110)
    assert editor.height() == 41 and editor.document().isEmpty()


def test_suggestion_driven_turns_reassess_then_stop(windows, monkeypatch):
    window = windows(mode="cloud")
    editor = window.input
    original = editor.placeholderText()
    predictions(window, monkeypatch, COMPARE, VERIFY, None)
    replies = iter((CHOICE, CHECK, "Local backups are configured and the restore test passed."))
    calls = []

    def respond(messages):
        calls.append(messages)
        return next(replies)

    monkeypatch.setattr(window.service.inference, "respond", respond)
    editor.setPlainText("Help me configure and verify a backup.")
    window.submit()
    wait_for(lambda: window.thread is None)
    for expected in (COMPARE, VERIFY):
        wait_for(lambda: editor.placeholderText() == expected)
        QTest.keyClick(editor, Qt.Key.Key_Tab)
        assert editor.toPlainText() == expected
        QTest.keyClick(editor, Qt.Key.Key_Return)
        wait_for(lambda: window.thread is None and editor._pending_follow_up is None)
        assert window.service.store.messages()[-2]["content"] == expected
    assert editor.placeholderText() == original
    assert len(calls) == 3 and all("orsi_followup" not in str(call) for call in calls)


def test_follow_up_after_reply_is_placeholder_until_tab(windows, monkeypatch):
    window = windows()
    editor = window.input
    original = editor.placeholderText()
    predictions(window, monkeypatch, VERIFY, COMPARE)
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CHECK)
    QTest.keyClicks(editor, "Check the backup")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None and editor.placeholderText() != original)
    suggestion = editor.placeholderText()
    assert "backup restore" in suggestion and editor.toPlainText() == ""
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert window.thread is None
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == suggestion and editor.placeholderText() == original
    assert window.thread is None and len(window.service.store.messages()) == 2
    editor.undo()
    assert not editor.toPlainText() and editor.placeholderText() == suggestion
    editor.redo()
    QTest.keyClicks(editor, " More")
    assert editor.toPlainText() == suggestion + " More"
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CHOICE)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None and "choose" in editor.placeholderText())
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert editor.placeholderText() == original and not editor.toPlainText()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == "\t"


def test_follow_up_draft_switch_and_failure(windows, monkeypatch):
    window = windows()
    predictions(window, monkeypatch, VERIFY, COMPARE)
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CHECK)
    editor = window.input
    original = editor.placeholderText()
    editor.setPlainText("First request")
    window.submit()
    wait_for(lambda: window.thread is None and editor.placeholderText() != original)
    session = window.service.store.session_id
    window.create_new_session()
    assert editor.placeholderText() == original
    editor.setPlainText("Second request")
    window.submit()
    wait_for(lambda: window.thread is None and editor.placeholderText() != original)
    second = window.service.store.session_id
    QTest.keyClicks(editor, "my draft")
    assert editor.placeholderText() == original
    editor.suggest_follow_up("Check the draft")
    QApplication.processEvents()
    assert editor.placeholderText() == original and editor.toPlainText() == "my draft"
    window._open_conversation(session)
    wait_for(lambda: window.thread is None and window._view_session_id == session)
    editor.suggest_follow_up(wrapped_prompt(editor, 3))
    wait_for(lambda: window.composer.height() > 110)
    window._open_conversation(second)
    wait_for(lambda: window.thread is None and window._view_session_id == second)
    wait_for(lambda: window.composer.height() == 110)
    assert editor.toPlainText() == "my draft" and editor.placeholderText() == original

    def fail(*args, **kwargs):
        raise ValueError("synthetic suggestion failure")

    monkeypatch.setattr(window.service.inference, "project_follow_up", fail)
    window.submit()
    wait_for(lambda: window.thread is None and editor._pending_follow_up is None)
    assert editor.placeholderText() == original and editor.isEnabled()
    assert window.service.store.messages()[-1]["content"] == CHECK


def test_stale_worker_and_identical_reply_from_wrong_origin_are_ignored(windows, monkeypatch):
    from app.ui.worker import ConversationWorker

    window = windows()
    original = window.input.placeholderText()
    predictions(window, monkeypatch, VERIFY, COMPARE)
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CHECK)
    run = window.service.run
    stale = ConversationWorker(window.service, "Older message")
    stale.finished.connect(window._worker_succeeded)
    origins = iter((("other-session", "turn-1"), (window.service.store.session_id, "turn-1")))

    def wrong_origin(*args, **kwargs):
        reply = run(*args, **kwargs)
        hint = kwargs["follow_up"]
        assert hint.origin
        hint.origin = next(origins)
        return reply

    monkeypatch.setattr(window.service, "run", wrong_origin)
    for request in ("First task", "Second task"):
        window.input.setPlainText(request)
        window.submit()
        stale.finished.emit(CHECK)
        assert not window._progress.closed
        wait_for(lambda: window.thread is None)
        assert window.input.placeholderText() == original
    assert len(window.service.store.messages()) == 4


def test_edit_then_clear_during_prediction_keeps_the_composer_empty(windows, monkeypatch):
    from threading import Event

    window = windows(mode="cloud")
    editor = window.input
    original = editor.placeholderText()
    started, cancelled = Event(), Event()

    def delayed(messages, *, cancellation):
        started.set()
        if cancellation.wait(5):
            cancelled.set()
        return '{"suggestion":"How do I test the previous restore?"}'

    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CHECK)
    monkeypatch.setattr(window.service.inference, "project_follow_up", delayed, raising=False)
    finished = []
    window._follow_up_ready.connect(lambda *args: finished.append(True))
    editor.setPlainText("Review the backup")
    window.submit()
    wait_for(started.is_set)
    editor.setPlainText("New draft")
    editor.clear()
    wait_for(lambda: finished and cancelled.is_set())
    assert editor.placeholderText() == original and editor.toPlainText() == ""


def test_general_follow_up_toggle_persists_without_changing_other_preferences(windows, tmp_path):
    window = windows()
    store = JsonStore(tmp_path / "ui.json")
    store.save({"unrelated": "keep"})
    window._preferences_store = store
    original = window.input.placeholderText()
    window.input.suggest_follow_up("Check the draft")
    wait_for(lambda: window.input.placeholderText() != original)
    window.settings_button.click()
    window.settings_panel.show_section("General")
    toggle = window.follow_up_toggle
    assert toggle.isChecked() and toggle.accessibleName() == "Follow up suggestions"
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    assert not toggle.isChecked() and window.input.placeholderText() == original
    assert store.load() == {"unrelated": "keep", "follow_up_suggestions": False}
    window.settings_panel.close_button.click()
    window.input.setPlainText("Check the disabled setting")
    window.submit()
    wait_for(lambda: window.thread is None)
    assert window.input.placeholderText() == original
    assert window.input._pending_follow_up is None
    restored = MainWindow(None, "TEST", preferences_store=store)
    try:
        assert not restored.follow_up_toggle.isChecked()
    finally:
        restored.close()
