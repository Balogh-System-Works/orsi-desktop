"""Desktop lifecycle integration using isolated profiles and no provider network."""
from contextlib import contextmanager, nullcontext
import os
import subprocess
import sys
from threading import Event
from time import monotonic, sleep

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.engine import InferenceEngine
from app.inference.hybrid import HybridInferenceEngine
from app.ui.instance import DesktopInstance
from app.ui.profile_application import ProfileApplication
from app.vault.profiles import ProfileManager
from app.vault.types import VaultLocked


def until(predicate, seconds=30):
    deadline = monotonic() + seconds
    while not predicate():
        assert monotonic() < deadline, "Workstation did not reach expected state"
        QApplication.processEvents()
        sleep(.01)


class Tray(QObject):
    def install(self):
        return True

    def shutdown(self):
        pass


class Stream(InferenceEngine):
    supports_text_streaming = True

    def __init__(self):
        self.release = Event()
        self.stopped = Event()
        self.requests = self.closes = 0

    def set_text_observer(self, observer):
        self.observer = observer

    def respond(self, messages):
        self.requests += 1
        self.observer("Synthetic partial answer")
        assert self.release.wait(50)
        return "Synthetic complete answer"

    def cancel_current_request(self):
        self.stopped.set()
        self.release.set()

    def close(self):
        self.closes += 1
        self.release.set()


class StreamingLocal(HybridInferenceEngine):
    def set_text_observer(self, observer=None):
        self.local.set_text_observer(observer)


def compose(profile_session, *, agent=None):
    engine = None if agent else StreamingLocal(local=Stream(), cloud=None)
    store = ConversationStore(profile_session.storage_path("state/conversation_v1/conversation.json"))
    service = ConversationService(agent.model if agent else engine, store, agent_runtime=agent,
                                  portable_root=agent.root if agent else None)
    service.profile_session = profile_session
    profile_session.register(stop=service.stop_for_profile, drain=service.drain_for_profile,
                             clear=service.clear_for_profile)
    return service, {"hostname": "synthetic"}, None, engine


@contextmanager
def workstation(tmp_path, *, agent=None, native=False, encrypted=False):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "installation"
    root.mkdir(exist_ok=True)
    manager = ProfileManager(root)
    manager.create(tmp_path / "first", encrypted=encrypted, password=b"synthetic test password 2027!")
    owner = ProfileApplication(app, root, lambda profile_session: compose(profile_session, agent=agent),
                               manager=manager, persistent=native)
    if not native:
        owner.enable_tray(Tray())
    try:
        owner.start()
        assert owner.tray is not None
        assert owner.window.isVisible() and manager.active
        owner.window.notifications.enabled = False
        yield owner
    finally:
        if not owner._shutting_down:
            if owner.window is not None:
                owner.request_quit()
                until(lambda: owner.window._close_complete)
            owner.shutdown()
        app.removeEventFilter(owner)
        app.aboutToQuit.disconnect(owner.shutdown)
        if owner.window is not None:
            owner.window.deleteLater()
        owner.deleteLater()
        app.processEvents()


def submit(owner):
    window = owner.window
    window.input.setPlainText("Give a synthetic response")
    window.submit()
    until(lambda: owner.runtime.partial_text == "Synthetic partial answer")
    return owner.runtime.turn


def test_single_host_stream_settings_and_idle(tmp_path):
    with workstation(tmp_path) as owner:
        window, runtime = owner.window, owner.runtime
        engine = runtime.inference.local
        window._set_tool_approval_required(False)
        # Isolate a single model request. The optional local follow-up pass
        # deliberately calls the same engine at the end of a successful turn.
        window.follow_up_toggle.setChecked(False)
        window.close()
        assert not window.isVisible() and not window._closing
        owner.check_idle()
        owner.activate()
        assert engine.requests == 0
        worker = submit(owner)
        identity = worker.task_id, worker.run_id, runtime.service.store.session_id
        window.window_controls.close_button.click()
        assert not window.isVisible() and not owner.application.quitOnLastWindowClosed()
        assert runtime.turn_thread.isRunning() and not engine.stopped.is_set()
        assert not window._tool_approval_required
        owner.activate()
        assert owner.window is window and window.runtime is owner.runtime is runtime
        assert window.service is runtime.service and window.inference is runtime.inference
        assert window.worker is worker and identity == (
            window._progress.task_id, window._progress.run_id, window.service.store.session_id)
        assert window.chat.stream_preview.text() == runtime.partial_text
        assert not window.model_selector.isEnabled()
        window.close()
        engine.release.set()
        until(lambda: runtime.turn is None)
        assert not window.isVisible()
        owner.activate()
        assert engine.requests == 1
        assert runtime.service.store.messages()[-1]["content"] == "Synthetic complete answer"
        assert not runtime.partial_text and window.model_selector.isEnabled()


def test_cancel_survives_detachment_and_quit_drains(tmp_path):
    with workstation(tmp_path) as owner:
        worker = submit(owner)
        runtime = owner.runtime
        engine = runtime.inference.local
        owner.window.cancel_current_task()
        owner.window.close()
        owner.activate()
        assert runtime.cancelling and engine.stopped.is_set()
        assert runtime.turn is worker and not owner.window.stop.isEnabled()
        until(lambda: runtime.turn is None)
        engine.release.clear()
        engine.stopped.clear()
        submit(owner)
        owner.window.close()
        owner.request_quit()
        owner.request_quit()
        until(lambda: owner.window._close_complete)
        assert runtime.turn is None and engine.closes == 1 and engine.stopped.is_set()
        assert not owner.window._shutdown_failed and runtime.revoked


@pytest.mark.skipif(os.name != "nt", reason="Native Windows prepared operation")
def test_pending_approval_retains_exact_operation(tmp_path):
    from tests.test_tool_approval_preferences import native_runtime

    target = tmp_path / "approved.txt"
    agent = native_runtime(tmp_path, "filesystem.write_text", {"path": str(target), "text": "approved\n"})
    agent.root = tmp_path / "portable"
    with workstation(tmp_path, agent=agent) as owner:
        window = owner.window
        window.input.setPlainText(f'Write text to "{target}":\napproved')
        window.submit()
        window.close()
        until(lambda: window._approval_panel is not None)
        panel, worker = window._approval_panel, window.worker
        record = owner.runtime.pending_approval
        assert not target.exists() and not window.isVisible()
        owner.activate()
        QTest.qWait(80)
        until(window.isActiveWindow, 3)
        window.close()
        QTest.qWait(80)
        owner.activate()
        QTest.qWait(80)
        assert window._approval_panel is panel and panel._record is record
        assert worker is window.worker and agent.approval_status(record.approval_id) == "pending"
        assert not target.exists()
        assert window.isActiveWindow()
        assert panel.isVisible() and panel.isEnabled()
        assert panel.hasFocus()
        QTest.keyClick(panel, Qt.Key.Key_Return)
        assert owner.runtime.pending_approval is None
        until(lambda: owner.runtime.turn is None)
        assert agent.approval_status(record.approval_id) == "consumed"
        assert owner.runtime.pending_approval is None and target.read_bytes() == b"approved\n"


@pytest.mark.parametrize("switch", [True, False])
def test_hidden_profile_revokes_before_replacement(tmp_path, switch):
    with workstation(tmp_path, encrypted=True) as owner:
        session, runtime = owner.manager.session, owner.runtime
        engine = runtime.inference.local
        submit(owner)
        owner.window.close()
        if switch:
            owner.transition(lambda: owner.manager.create(tmp_path / "second", encrypted=False))
        else:
            settings = owner.manager.settings()
            settings.save({**settings.load({}), "idle_lock_minutes": 1})
            owner.check_idle(now=owner.last_activity + 61)
        assert not owner.window.isVisible()
        assert runtime.revoked and not runtime.partial_text and runtime.pending_approval is None
        assert engine.stopped.is_set() and engine.closes == 1
        with pytest.raises(VaultLocked):
            session.require_active()
        owner.activate()
        assert owner.window.isVisible() and owner.runtime is not runtime
        assert owner.manager.active is switch
        if switch:
            assert owner.runtime.service.store.messages() == []
        else:
            assert owner.runtime.service is None and owner.window.login_panel.isVisible()


def test_portable_pin_excludes_workstation():
    from app.portable import frozen_source
    assert frozen_source.TAG == "portable-v1.0.0"
    assert frozen_source.REVISION == "afff027dff93a0eaec1c0efbe8beaaf65dcca838"
    assert frozen_source.SOURCE_SHA256 == "e81e16bc8eb91168a87f7c79c3661cd0a99c6401d59e34f788fbfb4827cc775a"


@pytest.mark.skipif(os.name != "nt", reason="Windows sign-in setting")
def test_sign_in_requires_opt_in_and_only_manages_this_launcher(tmp_path, monkeypatch):
    from app.ui.workstation_tray import SignInLaunch, winreg

    registry = {}
    def open_key(user, key, *args):
        assert user == winreg.HKEY_CURRENT_USER and key == SignInLaunch.key
        return nullcontext(registry)

    def read(key, name):
        if name not in key:
            raise FileNotFoundError
        return key[name]

    monkeypatch.setattr(winreg, "OpenKey", open_key)
    monkeypatch.setattr(winreg, "CreateKeyEx", open_key)
    monkeypatch.setattr(winreg, "QueryValueEx", read)
    monkeypatch.setattr(winreg, "SetValueEx", lambda key, name, _, kind, value: key.update({name: (value, kind)}))
    monkeypatch.setattr(winreg, "DeleteValue", lambda key, name: key.pop(name))
    setting = SignInLaunch(tmp_path / "with spaces")
    setting.launcher.parent.mkdir()
    setting.launcher.touch()
    assert not setting.enabled() and not registry
    setting.set_enabled(True)
    assert registry == {setting.name: (f'"{setting.launcher}"', winreg.REG_SZ)}
    assert setting.enabled() and not SignInLaunch(tmp_path).enabled()
    setting.set_enabled(False)
    assert not registry
    registry[setting.name] = ("unrelated", winreg.REG_SZ)
    with pytest.raises(OSError):
        setting.set_enabled(True)
    assert registry[setting.name][0] == "unrelated"


def test_close_during_unlock_returns_to_locked_tray(tmp_path):
    with workstation(tmp_path, encrypted=True) as owner:
        owner.transition(owner.manager.lock)
        login = owner.window
        entered = Event()

        def unlock(authenticated, check_cancelled):
            entered.set()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                check_cancelled()
                sleep(.01)
            raise TimeoutError

        owner._unlock_from(login, unlock)
        until(entered.is_set)
        login.close()
        until(lambda: not owner._transitioning)
        assert not owner.manager.active and not owner._quit_requested
        assert owner.runtime.service is None and not owner.window.isVisible()
        owner.activate()
        assert owner.window.login_panel.isVisible() and owner.window.login_panel.isEnabled()


@pytest.mark.skipif(os.environ.get("QT_QPA_PLATFORM") != "windows", reason="Requires interactive Windows Shell")
def test_native_tray_and_second_application(tmp_path):
    """Run separately on the Windows Qt platform. No real profile or Run entry."""
    import win32gui

    app = QApplication.instance() or QApplication([])
    root = tmp_path / "installation"
    primary = DesktopInstance(root, app)
    failures = []
    try:
        # The owner claims before startup, exactly as the production entry point does.
        assert primary.claim()
        with workstation(tmp_path, native=True) as owner:
            primary.activation_requested.connect(owner.activate)
            tray, runtime = owner.tray, owner.runtime
            assert tray._installed and not tray.sign_in.enabled()
            engine = runtime.inference.local

            def exercise():
                try:
                    worker = submit(owner)
                    owner.window.close()
                    assert not owner.window.isVisible()
                    code = """
import sys
from pathlib import Path
from app import main
from app.settings.paths import RuntimePaths
root = Path(sys.argv.pop())
main.PATHS = RuntimePaths(root, root/'config', root/'models', root/'state')
raise SystemExit(main.main())
"""
                    subprocess.run([sys.executable, "-I", "-B", "-c", code, str(root)], timeout=15,
                                   check=True, creationflags=subprocess.CREATE_NO_WINDOW)
                    until(owner.window.isVisible)
                    assert runtime.turn is worker and primary.owned and engine.requests == 1
                    owner.window.close()
                    win32gui.SendMessage(tray.hwnd, tray.callback_message, 0, 0x7B)
                    until(tray.menu.isVisible)
                    tray.menu.setActiveAction(tray.open_action)
                    QTest.keyClick(tray.menu, Qt.Key.Key_Return)
                    until(owner.window.isVisible)
                    assert owner.window.chat.stream_preview.text() == runtime.partial_text
                    owner.window.close()
                    win32gui.SendMessage(tray.hwnd, tray.callback_message, 0, 0x7B)
                    until(tray.menu.isVisible)
                    tray.menu.setActiveAction(tray.quit_action)
                    QTest.keyClick(tray.menu, Qt.Key.Key_Return)
                except BaseException as error:
                    failures.append(error)
                    owner.request_quit()

            QTimer.singleShot(0, owner, exercise)
            watchdog = QTimer(owner, singleShot=True)
            watchdog.timeout.connect(app.quit)
            watchdog.start(60000)
            assert app.exec() == 0
            watchdog.stop()
            if failures:
                raise failures[0]
            assert owner.window._close_complete and owner._shutting_down and not owner.shutdown_failed
            assert engine.stopped.is_set() and engine.closes == 1 and runtime.turn is None
            assert not tray._installed and not owner.manager.active
    finally:
        primary.close()
