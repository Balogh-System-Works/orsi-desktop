"""The window in Subscription mode: choosing a provider, signing in, usage, and no way back to paid Cloud by accident."""
import os
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.conversation import ConversationStore
from app.conversation.orchestrator import ConversationService
from app.inference.engine import InferenceUnavailable
from app.inference.hybrid import HybridInferenceEngine
from app.subscription.codex_account import Usage, UsageWindow
from app.subscription.codex_engine import CodexInferenceEngine
from app.ui.main_window import MainWindow
from app.ui.subscription import UsageRow, reset_time, window_name
from tests.test_openai_selection import make_service
from tests.test_subscription_engine import MODELS, FakeAccount, FakeServer, text


class WindowAccount(FakeAccount):
    provider_name, can_sign_out, finds_sign_in = "ChatGPT", True, False

    def __init__(self, server, *, signed_in=True):
        super().__init__(server)
        self.signing_in, self.error, self.observers, self.refreshed = False, None, [], 0
        self.usage = Usage((UsageWindow(300, 42, 4102444800), UsageWindow(10_080, 91, 4102444800)))
        self.set(signed_in)

    def set(self, signed_in):
        self.signed_in = signed_in
        self.models, self.default_model = (MODELS, "alpha") if signed_in else ((), None)
        self.recipient = "subscription:" + "a" * 64 if signed_in else None

    def observe(self, observer):
        self.observers.append(observer)
        return lambda: self.observers.remove(observer)

    def changed(self):
        for observer in tuple(self.observers):
            observer()

    def refresh(self, account=False):
        self.refreshed += 1

    def sign_out(self):
        self.set(False)
        self.changed()


@pytest.fixture
def opened(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    open_windows = []

    def open_window(*steps, signed_in=True, mode="subscription"):
        _, hybrid, cloud, _, requests = make_service(monkeypatch, tmp_path)
        account = WindowAccount(FakeServer(*steps), signed_in=signed_in)
        both = HybridInferenceEngine(local=hybrid.local, cloud=cloud, default_mode=mode, fallback_to_local=False,
                                     subscription=CodexInferenceEngine(account, owns_account=True))
        service = ConversationService(both, ConversationStore(tmp_path / "chat.json"))
        window = MainWindow(service, "SYNTHETIC-HOST", inference=both)
        window.resize(900, 700)
        window.show()
        app.processEvents()
        open_windows.append((window, service))
        return SimpleNamespace(window=window, service=service, account=account, inference=both, requests=requests, app=app,
                               picker=window.composer_model_selector.picker)
    yield open_window
    for window, service in open_windows:
        window.close()
        service.shutdown()


def names(picker):
    return [picker.models.item(row).text() for row in range(picker.models.count())]


def offered(here):
    selector = here.window.composer_model_selector
    return {selector.itemData(index).partition(":")[0] for index in range(selector.count())}


def test_api_models_and_the_plan_are_never_offered_together(opened):
    here = opened(mode="cloud")
    here.window.composer_model_selector.showPopup()
    assert here.picker.isVisible() and here.picker.provider == "cloud" and names(here.picker) == ["GPT-6 Luna", "GPT-6.1 Sol"]
    assert here.picker.buttons["subscription"].isHidden() and "subscription" not in offered(here)
    here.picker.hide()
    mode = here.window.model_selector
    mode.setCurrentIndex(mode.findData("subscription"))
    here.app.processEvents()
    assert here.inference.mode == "subscription" and offered(here) == {"subscription"}
    here.window.composer_model_selector.showPopup()
    assert [key for key, button in here.picker.buttons.items() if not button.isHidden()] == ["subscription"]
    assert names(here.picker) == [model.name for model in MODELS] and here.picker.accounts["subscription"].isVisible()
    here.picker._choose(here.picker.models.item(1))
    assert not here.picker.isVisible()
    assert here.inference.subscription.active_model == MODELS[1].id
    assert here.window.composer_model_selector.currentText() == MODELS[1].name
    assert here.window.reasoning_selector.isEnabled()
    assert here.inference.cloud.active_model == "gpt-6-luna" and not here.requests
    assert here.window.image_settings_page.isHidden() and str(here.window.settings_panel.image_hint.text())


def test_reasoning_belongs_to_the_model_of_the_subscription(opened):
    here = opened()
    slider = here.window.reasoning_selector.slider
    assert slider.maximum() == len(MODELS[0].supported_reasoning_efforts) - 1
    slider.setValue(slider.maximum())
    assert here.inference.subscription.catalog.current_profile.reasoning_effort == MODELS[0].supported_reasoning_efforts[-1]
    assert here.inference.cloud.catalog.current_profile.reasoning_effort == "none"


def test_a_message_goes_to_the_subscription_and_never_to_the_api(opened):
    here = opened([text("Hello from the plan.")])
    here.window.input.setPlainText("Synthetic question")
    here.window.send.click()
    for _ in range(1500):  # The first task of a process also loads its tools.
        if here.window.thread is None and len(here.service.store.messages()) == 2:
            break
        QTest.qWait(20)
    assert here.service.store.messages()[-1]["content"] == "Hello from the plan."
    assert not here.requests


def test_without_a_sign_in_nothing_is_sent_and_the_draft_stays(opened, monkeypatch):
    here = opened(signed_in=False)
    monkeypatch.setattr(here.window, "_ensure_cloud_ready", lambda: pytest.fail("asked for an API key"))
    here.window.input.setPlainText("Synthetic draft")
    here.window.send.click()
    here.app.processEvents()
    assert here.window.input.toPlainText() == "Synthetic draft" and not here.service.store.messages()
    here.window.composer_model_selector.showPopup()
    assert here.picker.provider == "subscription" and here.picker.accounts["subscription"].button.isVisible()


def test_signing_in_and_out_updates_the_window_from_another_thread(opened, monkeypatch):
    here = opened(signed_in=False)
    pages = []
    monkeypatch.setattr("app.ui.subscription.QDesktopServices.openUrl", lambda url: pages.append(url.toString()))
    here.account.sign_in = lambda: "https://auth.openai.com/synthetic"
    here.window.subscription_panels["subscription"]._act()
    QTest.qWait(100)
    assert pages == ["https://auth.openai.com/synthetic"]
    here.account.set(True)
    here.account.changed()
    here.app.processEvents()
    assert here.window.composer_model_selector.currentText() == MODELS[0].name
    here.window.subscription_panels["subscription"]._act()
    QTest.qWait(100)
    assert not here.inference.subscription.ready
    assert "Sign in" in str(here.window.subscription_panels["subscription"].button.text())


def test_a_failed_sign_in_is_explained(opened):
    here = opened(signed_in=False)
    here.account.sign_in = Mock(side_effect=InferenceUnavailable("Codex is not installed."))
    here.window.subscription_panels["subscription"]._act()
    QTest.qWait(100)
    assert str(here.window.subscription_panels["subscription"].feedback.text()) == "Codex is not installed."


def test_usage_shows_both_windows_of_the_plan(opened):
    here = opened()
    here.window.composer_model_selector.showPopup()
    assert not here.picker.accounts["subscription"].rows and not here.picker.findChildren(UsageRow)  # Settings and the inspector show it.
    here.picker.hide()
    rows = here.window.subscription_panels["subscription"].rows
    assert [str(row.name.text()) for row in rows] == ["5-hour limit", "Weekly limit"]
    assert [row.bar.used for row in rows] == [42, 91]
    assert "42% used" in str(rows[0].detail.text()) and here.account.refreshed
    assert str(window_name(1440 * 3)) == "3-day limit" and reset_time(None) == "" and reset_time(1) == ""


def test_a_second_click_on_the_selector_closes_the_picker(opened):
    here = opened()
    selector, picker = here.window.composer_model_selector, here.picker

    class Replay(QObject):
        """Windows gives the click that closed a popup to what is below it, unless the popup says otherwise."""
        def eventFilter(self, watched, event):  # noqa: N802
            if event.type() == QEvent.Type.Hide and not watched.testAttribute(Qt.WidgetAttribute.WA_NoMouseReplay):
                QTimer.singleShot(0, lambda: QTest.mouseClick(selector, Qt.MouseButton.LeftButton))
            return False
    replay = Replay()
    picker.installEventFilter(replay)
    for _ in range(3):  # Qt forgets the popup's wish each time it opens.
        QTest.mouseClick(selector, Qt.MouseButton.LeftButton)
        assert picker.isVisible()
        QTest.qWait(30)
        QTest.mouseClick(picker, Qt.MouseButton.LeftButton, pos=picker.mapFromGlobal(selector.mapToGlobal(selector.rect().center())))
        QTest.qWait(60)
        assert not picker.isVisible()
    selector.showPopup()
    selector.showPopup()  # The same click, when it reaches the selector first.
    assert not picker.isVisible()


def test_a_provider_without_models_or_with_a_search_word_is_handled(opened):
    here = opened(signed_in=False)
    here.window.composer_model_selector.showPopup()
    assert names(here.picker) == []
    QTest.keyClick(here.picker, Qt.Key.Key_Escape)
    assert not here.picker.isVisible() and here.inference.mode == "subscription"


def test_live_is_one_honest_choice_on_a_plan_and_keeps_the_cloud_version(opened):
    from app.ui.voice_settings import VoiceSettingsPage
    from app.settings.voice import VoiceSettings
    here = opened()
    settings = VoiceSettings()
    settings.select(model="gpt-live-1.1")
    service = SimpleNamespace(voice_settings=settings, select_voice_settings=settings.select, inference=here.inference)
    page = VoiceSettingsPage(service)
    try:
        labels = [page.model.itemText(index) for index in range(page.model.count())]
        assert [label for label in labels if "Live" in label] == ["Live · ChatGPT plan"] and "GPT-Live" not in str(labels)
        assert page.model.currentText() == "Live · ChatGPT plan"
        page.model.setCurrentIndex(page.model.findText("Dictation · ChatGPT plan"))
        assert settings.current.model == "gpt-transcribe"
        settings.select(model="gpt-live-1.1")
        page._preferences = settings.current
        here.inference._mode = "cloud"
        page._refresh()
        assert page.model.currentText().startswith("GPT-Live-1.1") and page.model.findText("Live · ChatGPT plan") < 0
    finally:
        page.close()


def test_speech_uses_the_subscription_and_not_the_api_key(opened):
    here = opened()
    assert here.window._speech_backend() == (here.inference.subscription, True)
    here.account.set(False)
    assert here.window._speech_backend() == (here.inference.subscription, False)
