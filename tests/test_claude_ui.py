"""Claude beside ChatGPT in the window: one picker, one place for usage, and nothing offered that Claude cannot do."""
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from app.conversation import ConversationStore
from app.conversation.orchestrator import ConversationService
from app.inference.hybrid import HybridInferenceEngine
from app.subscription.claude_account import ClaudeAccount
from app.subscription.claude_engine import ClaudeInferenceEngine
from app.subscription.codex_engine import CodexInferenceEngine
from app.ui import model_picker
from app.ui.main_window import MainWindow
from tests.test_claude_subscription import program, until  # noqa: F401 - a fixture
from tests.test_openai_selection import make_service
from tests.test_subscription_engine import FakeServer, text
from tests.test_subscription_ui import WindowAccount, names, offered


@pytest.fixture
def opened(program, monkeypatch, tmp_path):  # noqa: F811
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(model_picker, "CLAUDE_LOGO", tmp_path / "logos" / "claude.svg")
    made = []

    def open_window(*, mode="claude", known=True):
        _, hybrid, cloud, _, requests = make_service(monkeypatch, tmp_path)
        claude = ClaudeInferenceEngine(ClaudeAccount(program.home), owns_account=True)
        if known:
            claude.account._refresh()
        chatgpt = WindowAccount(FakeServer([*text("From ChatGPT.")]))
        both = HybridInferenceEngine(local=hybrid.local, cloud=cloud, default_mode=mode, fallback_to_local=False,
                                     subscription=CodexInferenceEngine(chatgpt, owns_account=True), claude=claude)
        service = ConversationService(both, ConversationStore(tmp_path / "chat.json"))
        window = MainWindow(service, "SYNTHETIC-HOST", inference=both)
        window.resize(900, 700)
        window.show()
        app.processEvents()
        made.append((window, service))
        return SimpleNamespace(window=window, service=service, inference=both, claude=claude, chatgpt=chatgpt, app=app,
                               requests=requests, picker=window.composer_model_selector.picker)
    yield open_window
    for window, service in made:
        window.close()
        service.shutdown()


def test_both_plans_are_offered_together_and_never_with_the_api(opened):
    here = opened()
    selector = here.window.composer_model_selector
    assert offered(here) == {"subscription", "claude"} and selector.currentText() == "Alpha 1"
    selector.showPopup()
    assert here.picker.provider == "claude" and names(here.picker) == ["Alpha 1", "Haiku 1"]
    shown = [mode for mode, button in here.picker.buttons.items() if not button.isHidden()]
    assert shown == ["subscription", "claude"] and str(here.picker.buttons["claude"].toolTip()) == "Claude"
    here.picker.buttons["subscription"].click()
    assert here.picker.accounts["claude"].isHidden() and names(here.picker)[0] != "Alpha 1"
    here.picker._choose(here.picker.models.item(0))
    assert here.inference.mode == "subscription"
    here.window.model_selector.setCurrentIndex(here.window.model_selector.findData("cloud"))
    assert offered(here).isdisjoint({"subscription", "claude"})


def test_a_message_is_answered_by_claude_and_nobody_else(opened, program):  # noqa: F811
    here = opened()
    here.window.input.setPlainText("Hello Claude")
    here.window.submit()
    deadline = lambda: (here.app.processEvents(), here.window.thread is None and here.service.store.messages()[-1:]
                        and here.service.store.messages()[-1]["role"] == "assistant")[1]
    until(deadline, 20)
    assert here.service.store.messages()[-1]["content"] == "echo: Hello Claude"
    assert not here.requests and not here.chatgpt._server.threads


def test_without_a_sign_in_the_draft_stays_and_there_is_never_a_sign_out(opened, program):  # noqa: F811
    program.setup(signed_in=False)
    here = opened()
    panel = here.window.subscription_panels["claude"]
    assert not here.claude.ready and str(panel.button.text()) == "Sign in with Claude"
    here.window.input.setPlainText("Keep me")
    here.window.submit()
    assert here.window.input.toPlainText() == "Keep me" and not program.said()
    panel._act()
    until(lambda: (here.app.processEvents(), here.claude.ready and panel.button.isHidden())[1])
    assert panel.button.isHidden() and "Pro plan" in str(panel.status.text())  # It is also the user's own Claude Code.
    assert not here.window.subscription_panels["subscription"].button.isHidden()


def test_speech_and_images_are_explained_and_not_offered(opened, monkeypatch):
    here = opened()
    assert here.window._live_backend() is None and not here.inference.supports_image_generation
    backend, ready = here.window._speech_backend()
    assert backend is here.claude and ready and not callable(backend.transcribe_voice)
    notices = []
    monkeypatch.setattr(here.window, "_attachment_notice", notices.append)
    here.window._start_dictation(SimpleNamespace())
    assert "Claude cannot listen or speak" in str(notices[0])
    here.window._sync_image_settings()
    assert "Claude cannot make images" in str(here.window.settings_panel.image_hint.text())


def test_the_logo_comes_only_from_the_users_own_file(opened):
    here = opened()
    selector, ink = here.window.composer_model_selector, QColor("#ff0000")
    picture = lambda: model_picker.provider_icon(selector, "claude", 18, ink).pixmap(18, 18).toImage()
    ours = picture()
    model_picker.CLAUDE_LOGO.parent.mkdir()
    model_picker.CLAUDE_LOGO.write_text('<svg viewBox="0 0 10 10" xmlns="http://www.w3.org/2000/svg">'
                                        '<path fill="#d9dde3" d="M0 0h10v10H0z"/></svg>', encoding="utf-8")
    own = picture()
    assert own != ours and own.pixelColor(own.width() // 2, own.height() // 2) == ink
    model_picker.CLAUDE_LOGO.write_text("not a picture", encoding="utf-8")
    assert picture() == ours


def test_no_claude_logo_is_part_of_the_project():
    root = model_picker.PATHS.root
    assert model_picker.Path(__file__).parents[1] == root and "state/**" in (root / ".gitignore").read_text(encoding="utf-8").split()
    assert not [path for path in (root / "app").rglob("*") if "claude" in path.name.lower() and path.suffix in {".svg", ".png", ".ico"}]


def test_every_plan_has_the_same_height_and_a_long_list_scrolls(opened):
    here = opened()
    many = tuple(here.chatgpt.models[0].model_copy(update={"id": f"m{n}", "name": f"Model {n}"}) for n in range(10))
    here.chatgpt.models = many
    here.chatgpt.changed()
    here.app.processEvents()
    selector, picker = here.window.composer_model_selector, here.picker
    selector.showPopup()
    height, bar = picker.height(), picker.models.verticalScrollBar()
    here.app.processEvents()
    assert picker.provider == "claude" and not bar.isVisible() and not picker.search.isVisible()
    picker.buttons["subscription"].click()
    here.app.processEvents()
    assert picker.height() == height and picker.models.count() == 10
    assert bar.isVisible() and picker.search.isVisible()
    rows = [picker.models.visualItemRect(picker.models.item(row)) for row in range(5)]
    assert rows[3].bottom() < picker.models.viewport().height() <= rows[4].top()  # Exactly four, with no sliver of a fifth.
    picker.search.setText("Model 7")
    assert names(picker) == ["Model 7"] and picker.height() == height
    picker.search.clear()
    # The chosen model is in view when the list opens again.
    picker.show_provider("subscription")
    picker._choose(picker.models.item(9))
    here.app.processEvents()
    selector.showPopup()
    here.app.processEvents()
    assert picker.height() == height
    assert picker.models.viewport().rect().contains(picker.models.visualItemRect(picker.models.currentItem()).center())
