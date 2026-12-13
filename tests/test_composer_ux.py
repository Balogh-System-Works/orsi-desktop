"""Keyboard and layout regressions using the actual chat editor and synthetic replies."""
from tests.test_attachment_composer import wait_for, windows
from tests.test_ui_motion import wheel
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.state.storage import JsonStore
from app.ui.main_window import MainWindow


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
    assert window.composer.height() == 110 and window.input.height() == 41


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


def test_follow_up_after_reply_is_placeholder_until_tab(windows, monkeypatch):
    window = windows()
    editor = window.input
    original = editor.placeholderText()
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: "Here is the code.\n```py\npass\n```")
    QTest.keyClicks(editor, "Show me a function")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None and editor.placeholderText() != original)
    suggestion = editor.placeholderText()
    assert "test" in suggestion and editor.toPlainText() == ""
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert window.thread is None
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == suggestion and editor.placeholderText() == original
    assert window.thread is None and len(window.service.store.messages()) == 2
    editor.undo()
    assert not editor.toPlainText() and editor.placeholderText() == original
    editor.redo()
    QTest.keyClicks(editor, " More")
    assert editor.toPlainText() == suggestion + " More"
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: "Two options are available.")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None and "recommend" in editor.placeholderText())
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert editor.placeholderText() == original and not editor.toPlainText()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == "\t"


def test_follow_up_draft_switch_and_failure(windows, monkeypatch):
    window = windows()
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
    editor.suggest_follow_up("code", False)
    QApplication.processEvents()
    assert editor.placeholderText() == original and editor.toPlainText() == "my draft"
    window._open_conversation(session)
    wait_for(lambda: window.thread is None and window._view_session_id == session)
    editor.suggest_follow_up("code", False)
    window._open_conversation(second)
    wait_for(lambda: window.thread is None and window._view_session_id == second)
    assert editor.toPlainText() == "my draft" and editor.placeholderText() == original

    def fail(*args):
        raise ValueError("synthetic suggestion failure")

    monkeypatch.setattr("app.ui.composer._follow_up", fail)
    window.submit()
    wait_for(lambda: window.thread is None)
    assert editor.placeholderText() == original and editor.isEnabled()
    assert window.service.store.messages()[-1]["content"] == "Reply"


def test_general_follow_up_toggle_persists_without_changing_other_preferences(windows, tmp_path):
    window = windows()
    store = JsonStore(tmp_path / "ui.json")
    store.save({"unrelated": "keep"})
    window._preferences_store = store
    original = window.input.placeholderText()
    window.input.suggest_follow_up("code", False)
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
    restored = MainWindow(None, "TEST", preferences_store=store)
    try:
        assert not restored.follow_up_toggle.isChecked()
    finally:
        restored.close()
