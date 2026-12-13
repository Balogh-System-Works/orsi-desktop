"""Keyboard and layout regressions using the actual chat editor and synthetic replies."""
from tests.test_attachment_composer import wait_for, windows
from tests.test_ui_motion import wheel
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.state.storage import JsonStore
from app.ui.main_window import MainWindow
from app.ui.composer import _follow_up
from app.ui.motion_runtime import MotionPolicy


CODE_REPLY = "Here is the code.\n```py\npass\n```"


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


def test_social_and_unproductive_exchanges_leave_the_placeholder_alone(windows, monkeypatch):
    window = windows()
    original = window.input.placeholderText()
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CODE_REPLY)
    window.input.setPlainText("hey")
    window.submit()
    wait_for(lambda: window.thread is None)
    assert window.input.placeholderText() == original
    assert _follow_up(CODE_REPLY, False, "Great, thanks!") is None
    assert _follow_up("What code do you need help with?", False, "Help me") is None
    assert _follow_up("I can help with code, recipes or travel plans.", False, "What can you do?") is None
    assert _follow_up("You're welcome!", False, "Much appreciated") is None
    assert _follow_up(CODE_REPLY, False, "Hey, write a function")


def test_explanation_offers_editable_topic_follow_up_after_worker_finishes(windows, monkeypatch):
    window = windows()
    editor = window.input
    original = editor.placeholderText()
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: (
        "Compound interest means you earn interest on both your initial savings and previous interest. "
        "Would you like an example?"))
    editor.setPlainText("Can you explain compound interest?")
    window.submit()
    wait_for(lambda: window.thread is None)
    QTest.qWait(100)
    suggestion = editor.placeholderText()
    assert suggestion != original and "compound interest" in suggestion
    assert not editor.toPlainText()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == suggestion and window.thread is None
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: (
        "Suppose you deposit 100 at 5 percent. You have 105 after a year."))
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None)
    assert "misunderstand" in editor.placeholderText() and "compound interest" in editor.placeholderText()


def test_follow_ups_use_prose_and_steps_without_picking_up_empty_offers():
    assert "recommend" in _follow_up(
        "SQLite runs in your app, whereas PostgreSQL runs as a separate server.",
        False, "SQLite vs PostgreSQL?")
    assert "step" in _follow_up(
        "1. Open Settings.\n2. Select your profile.\n3. Enable backups.",
        False, "How do I enable automatic backups?")
    assert "photosynthesis" in _follow_up(
        "Photosynthesis uses sunlight to turn water and carbon dioxide into sugars.",
        False, "How does photosynthesis work?")
    assert _follow_up("What kind of setup do you have in mind?", False, "Help with setup") is None
    assert _follow_up("Paris is the capital of France.", False, "What is the capital of France?") is None
    assert _follow_up("Of course! Would you like an example?", False, "Can you explain interest?") is None


def test_follow_up_after_ordinary_prose_in_cloud_mode(windows, monkeypatch):
    window = windows(mode="cloud")
    editor = window.input
    original = editor.placeholderText()
    reply = ("Air molecules scatter shorter wavelengths of sunlight more strongly than longer ones. "
             "More blue light reaches your eyes from every direction.")
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: reply)
    editor.setPlainText("Why is the sky blue?")
    window.submit()
    wait_for(lambda: window.thread is None)
    QApplication.processEvents()
    prompt = editor.placeholderText()
    assert prompt != original and "example" in prompt
    assert not editor.toPlainText()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == prompt and window.thread is None
    assert _follow_up(reply, False, prompt) is None


def test_follow_up_for_diagnosis_prose_instructions_and_unlabelled_lists():
    assert "cause" in _follow_up(
        "I found the cause. The editor only suggests a follow-up when the reply matches one of a few patterns.",
        False, "Check why suggestions are not working")
    assert "check" in _follow_up(
        "Open Settings, select your profile and turn on automatic backups. You can choose a destination folder there.",
        False, "How can I enable backups?")
    assert "first" in _follow_up(
        "Keep the scope small.\n- One character\n- One short level\n- One goal",
        False, "What should my first game include?")


def test_follow_up_skips_social_turns_and_requests_for_clarification():
    reply = ("Your operating system determines which settings menu you need to open and where "
             "the backup controls appear.")
    assert _follow_up(reply, False, "Hello!") is None
    assert _follow_up(reply + " Which operating system are you using?", False, "How do I enable backups?") is None
    assert _follow_up("I need a few details before I can suggest a solution.\n"
                      "- Your operating system\n- The error message", False, "Fix the backup error") is None
    assert _follow_up(reply + " Would you like an example?", False, "Tell me more about backups")


def test_follow_up_for_short_answers_needs_a_clear_next_step():
    assert "example" in _follow_up(
        "Water expands when freezing because ice crystals form an open structure.",
        False, "Why does ice float?")
    assert "check" in _follow_up(
        "Share the folder with your team using the Share button.",
        False, "How do I share a folder?")
    assert "watch out" in _follow_up(
        "I recommend starting with a small prototype to validate your approach.",
        False, "Where should I begin?")
    assert _follow_up("The first public release took place on a Friday in April.", False, "When was it released?") is None


def test_accepted_suggestion_progresses_from_comparison_to_recommendation(windows, monkeypatch):
    window = windows()
    editor = window.input
    original = editor.placeholderText()
    replies = iter((
        "Two options:\n- A desktop app runs offline.\n- A web app works across devices.",
        "I'd recommend a desktop app with Markdown files and a rebuildable SQLite index. "
        "Before building storage, decide whether encryption is required. "
        "An encrypted vault makes search and backups more complex.",
        "Start by testing search, then restore a backup with the vault locked.",
    ))
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: next(replies))
    editor.setPlainText("Compare two approaches for my notes app.")
    window.submit()
    wait_for(lambda: window.thread is None)
    first = editor.placeholderText()
    assert "recommend" in first
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == first
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None)
    second = editor.placeholderText()
    assert window.service.store.messages()[-2]["content"] == first
    assert second not in (original, first) and "encryption" in second.lower()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None)
    assert editor.placeholderText() == original


def test_recent_turns_advance_topic_and_prevent_repeat_prompts():
    request = "Explain compound interest"
    reply = "Compound interest means you earn interest on both your savings and prior interest."
    example = _follow_up(reply, False, request)
    history = ((request, reply),)
    worked = "Suppose you deposit 100 at 5 percent. You have 105 after a year."
    assert "misunderstand" in _follow_up(worked, False, example, history)
    assert _follow_up(worked, False, example) is None
    assert _follow_up(reply, False, request, history + ((example, worked),)) is None
    assert _follow_up(CODE_REPLY, False, "What edge cases should I test?") is None
    assert _follow_up(reply, False, "Thanks!", history) is None


def test_follow_up_after_reply_is_placeholder_until_tab(windows, monkeypatch):
    window = windows()
    editor = window.input
    original = editor.placeholderText()
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CODE_REPLY)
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
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: "Two options:\n- A is fast\n- B is cheap")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_for(lambda: window.thread is None and "recommend" in editor.placeholderText())
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert editor.placeholderText() == original and not editor.toPlainText()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == "\t"


def test_follow_up_draft_switch_and_failure(windows, monkeypatch):
    window = windows()
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CODE_REPLY)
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
    editor.suggest_follow_up(CODE_REPLY, False)
    QApplication.processEvents()
    assert editor.placeholderText() == original and editor.toPlainText() == "my draft"
    window._open_conversation(session)
    wait_for(lambda: window.thread is None and window._view_session_id == session)
    editor.suggest_follow_up(CODE_REPLY, False)
    window._open_conversation(second)
    wait_for(lambda: window.thread is None and window._view_session_id == second)
    assert editor.toPlainText() == "my draft" and editor.placeholderText() == original

    def fail(*args):
        raise ValueError("synthetic suggestion failure")

    monkeypatch.setattr("app.ui.composer._follow_up", fail)
    window.submit()
    wait_for(lambda: window.thread is None)
    assert editor.placeholderText() == original and editor.isEnabled()
    assert window.service.store.messages()[-1]["content"] == CODE_REPLY


def test_general_follow_up_toggle_persists_without_changing_other_preferences(windows, tmp_path, monkeypatch):
    window = windows()
    monkeypatch.setattr(window.service.inference, "respond", lambda messages: CODE_REPLY)
    store = JsonStore(tmp_path / "ui.json")
    store.save({"unrelated": "keep"})
    window._preferences_store = store
    original = window.input.placeholderText()
    window.input.suggest_follow_up(CODE_REPLY, False)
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
