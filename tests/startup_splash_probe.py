"""Exercise the real desktop entry point with synthetic storage and no providers."""
import json
from pathlib import Path
import sys
from time import monotonic, sleep

SOURCE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE_ROOT))
sys.path.append(str(SOURCE_ROOT / "runtime/python/Lib/site-packages"))
# The isolated pythonw child needs the parent's test dependencies for fixtures.
if __name__ == "__main__" and len(sys.argv) > 4:
    sys.path.append(sys.argv.pop(4))

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import QLineEdit, QPushButton
from shiboken6 import isValid

import app.main as desktop
import app.ui.personal_profile as profile_ui
import app.ui.profile_application as owner_ui
import app.ui.profile_loading as loading_ui
from app.settings.paths import RuntimePaths
from app.vault.profiles import ProfileManager
from tests.test_settings_presentation import helper_window
from tests.test_vault_controls import PASSWORD, build_synthetic


def exercise_controls(handle, cover, action):
    """Target only the synthetic helper's HWND, without moving the system cursor."""
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL("user32")
    user.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.GetDpiForWindow.argtypes = [wintypes.HWND]
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user.IsZoomed.argtypes = user.IsIconic.argtypes = [wintypes.HWND]

    def click(offset, completed):
        bounds = wintypes.RECT()
        assert user.GetClientRect(handle, ctypes.byref(bounds))
        scale = user.GetDpiForWindow(handle) / 96
        point = bounds.right - round(offset * scale) + (round(22 * scale) << 16)
        assert user.PostMessageW(handle, 0x0201, 1, point)
        assert user.PostMessageW(handle, 0x0202, 0, point)
        deadline = monotonic() + 2
        while not completed() and monotonic() < deadline:
            sleep(.005)
        assert completed(), (offset, action, cover._state)

    click(70, lambda: user.IsZoomed(handle) and cover._state == Qt.WindowState.WindowMaximized)
    click(70, lambda: not user.IsZoomed(handle) and cover._state == Qt.WindowState.WindowNoState)
    if action == "maximize":
        click(70, lambda: user.IsZoomed(handle) and cover._state == Qt.WindowState.WindowMaximized)
    elif action == "minimize":
        click(114, lambda: user.IsIconic(handle) and cover._state == Qt.WindowState.WindowMinimized)
    else:
        click(26, lambda: cover.close_requested)


def run(root, selection, action):
    root.mkdir()
    report = {"selection": selection, "action": action, "covers": [], "compositions": 0}
    manager = ProfileManager(root)
    if selection != "fresh":
        encrypted = selection in {"locked", "missing-encrypted"}
        manager.create(root / "profiles/selected", mode="portable", encrypted=encrypted,
                       password=PASSWORD if encrypted else b"")
        manager.lock()
        if selection.startswith("missing-"):
            (root / "profiles/selected").rename(root / "profiles/disconnected")
    active_cover = None
    desktop_owner = None
    phase = "launch"
    prepared = []
    panel_frames = []
    interactive = action in {"maximize", "minimize", "close"}

    def verify_reveal(reveal, geometry):
        assert reveal is not None and reveal.isVisible() and reveal.geometry() == geometry
        assert reveal.window_controls.isVisible()
        assert not reveal.app_controls.isVisible()
        assert not any(button.isEnabled() or button.hasFocus() for button in (
            reveal.new_session_button, reveal.settings_button, reveal.history_button))
        if reveal.service is not None:
            assert reveal._history_loaded and reveal.history_sidebar.list.count() == 2
            assert prepared[-1] is reveal.service
        else:
            assert reveal.history_sidebar.list.count() == 0

    def verify_ready(reveal):
        assert reveal.app_controls.isVisible() == (reveal.service is not None)
        if reveal.service is not None:
            reveal.history_button.click()
            assert reveal._history_list_thread is None, "Opening the prepared sidebar started another read"
            reveal.history_button.click()

    class ObservedCover(loading_ui.ProfileLoadingCover):
        def present(self):
            nonlocal active_cover
            super().present()
            assert self.fallback is None and self.process.poll() is None
            self.observed_process = self.process
            handle = helper_window(self.process.pid)
            image = loading_ui.QApplication.primaryScreen().grabWindow(handle)
            assert not image.isNull()
            image.save(str(root / f"{phase}-splash.png"))
            report["covers"].append({"phase": phase, "native_visible": True, "topmost": True,
                                     "finished": False})
            active_cover = self

        def dismiss(self, reveal=None):
            nonlocal active_cover
            if interactive:
                assert not reveal.app_controls.isVisible()
            else:
                verify_reveal(reveal, self.geometry)
            super().dismiss(reveal)
            if interactive:
                assert reveal.isMaximized() == (action == "maximize")
                assert reveal.isMinimized() == (action == "minimize")
                assert reveal.isVisible() == (action != "close")
            else:
                verify_ready(reveal)
            assert self.observed_process.poll() == 0 and self.process is None
            report["covers"][-1]["finished"] = True
            active_cover = None
            if phase == "launch":
                callback = desktop_owner.application.quit if action == "none" or interactive else desktop_owner.continue_login
                QTimer.singleShot(0, callback)

    class ObservedUnlockProgress(loading_ui.ProfileLoadingWindow):
        backdrop_visible_at_first_paint = None
        covered_at_login_hide = False

        def eventFilter(self, watched, event):
            if watched is self._previous and event.type() == QEvent.Type.Hide:
                self.covered_at_login_hide = (
                    self.isVisible() and self._painted and self.windowHandle().opacity() == 1.
                    and self.geometry() == watched.geometry())
                self.windowHandle().opacityChanged.disconnect(self.sample_entry)
                watched.windowHandle().opacityChanged.disconnect(self.sample_entry)
                watched.removeEventFilter(self)
            return super().eventFilter(watched, event)

        def sample_entry(self, *_):
            covered = (self._previous.isVisible() and self._previous.windowHandle().opacity() == 1.
                       and self._previous.geometry() == self.geometry())
            self.entry.append((self.windowHandle().opacity(), covered))

        def paintEvent(self, event):
            if self.backdrop_visible_at_first_paint is None:
                self.backdrop_visible_at_first_paint = (
                    self._previous.isVisible() and self._previous.geometry() == self.geometry())
            super().paintEvent(event)

        def present(self, **kwargs):
            nonlocal active_cover
            shutter = self._previous.login_panel.shutter
            assert shutter.state() == shutter.State.Stopped and shutter.currentTime() == shutter.duration()
            assert len(set(panel_frames)) >= 3, "Missing password panel animation"
            assert all(opaque and alone for _, opaque, alone in panel_frames), "Splash overlapped the panel"
            report["panel_frames"] = len(panel_frames)
            super().present(**kwargs)
            assert self.winId() and self.isVisible()
            assert self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
            self.entry = []
            self.sample_entry()
            self._previous.installEventFilter(self)
            self._previous.windowHandle().opacityChanged.connect(self.sample_entry)
            self.windowHandle().opacityChanged.connect(self.sample_entry)
            report["covers"].append({"phase": phase, "native_visible": True, "topmost": True, "finished": False})
            active_cover = self

        def dismiss(self, reveal=None):
            nonlocal active_cover
            verify_reveal(reveal, self.geometry())
            assert self.backdrop_visible_at_first_paint, "Login disappeared before splash exposure"
            assert self.covered_at_login_hide, "Login hidden before full splash coverage"
            assert all(covered for _, covered in self.entry), "Desktop exposed during crossfade"
            frames = [alpha for alpha, _ in self.entry]
            assert frames[0] == 0. and frames[-1] == 1. and frames == sorted(frames)
            assert len(set(frames)) >= 5 and any(.4 < alpha < .6 for alpha in frames)
            report["covers"][-1]["crossfade_frames"] = len(frames) - 2
            report["covers"][-1]["covered_at_login_hide"] = self.covered_at_login_hide
            opacity = []
            self.windowHandle().opacityChanged.connect(opacity.append)
            super().dismiss(reveal)
            assert any(0 < value < 1 for value in opacity), "Missing intermediate reveal frames"
            verify_ready(reveal)
            assert not self.isVisible()
            report["covers"][-1]["finished"] = True
            active_cover = None

    def require_visible_cover():
        assert active_cover is not None
        if action == "close" and active_cover.close_requested:
            assert active_cover.close_requested
        elif isinstance(active_cover, ObservedCover):
            helper_window(active_cover.process.pid)
        else:
            assert active_cover.isVisible()

    def build(**kwargs):
        require_visible_cover()
        if interactive:
            exercise_controls(helper_window(active_cover.process.pid), active_cover, action)
        sleep(.2)  # Composition deliberately blocks the parent's Qt event loop.
        report["compositions"] += 1
        composition = build_synthetic(**kwargs)
        service, host, error, inference = composition
        if service is None:
            from app.conversation import ConversationService, ConversationStore
            from tests.test_conversation import RecordingInference
            service = ConversationService(RecordingInference("Result"), ConversationStore(root / "legacy/chat.json"))
            composition = service, host, error, inference
        service.store.append("user", "Synthetic saved topic")
        service.new_session(preserve_history=True)
        actual_list = service.list_sessions
        def listing(**options):
            require_visible_cover()
            sleep(.2)
            prepared.append(service)
            return actual_list(**options)
        service.list_sessions = listing
        return composition

    class ObservedOwner(owner_ui.ProfileApplication):
        def start(self):
            nonlocal desktop_owner
            desktop_owner = self
            super().start()
            assert len(report["covers"]) == 1, "Fresh launch did not present the splash"
            if selection == "locked":
                assert self.window.login_panel.isVisible() and report["compositions"] == 0
            elif selection == "fresh":
                assert self.window.login_panel.isVisible() and report["compositions"] == 0
                assert [button.text() for button in self.window.personal_profile_page.findChildren(QPushButton)] == ["Create profile"]
            elif selection.startswith("missing-"):
                page = self.window.personal_profile_page
                assert self.window.login_panel.isVisible() and report["compositions"] == 0
                assert "could not be found" in page.status.text() and not page.findChildren(QLineEdit)
                assert "Check location again" in [button.text() for button in page.findChildren(QPushButton)]

        def continue_login(self):
            nonlocal phase
            waiting = False
            try:
                phase = action
                old = self.window
                old.setGeometry(100, 100, 760, 600)
                page = old.personal_profile_page
                if action == "create":
                    self.transition(lambda: self.manager.create(root / "profiles/created", mode="portable", password=PASSWORD))
                    assert self.manager.active
                elif action == "unlock":
                    page.password.setText(PASSWORD.decode())
                    page._unlock()
                    shutter = old.login_panel.shutter
                    paint = shutter.paint

                    def observe_panel(painter, bounds):
                        paint(painter, bounds)
                        if 0 < shutter.currentTime() < shutter.duration():
                            panel_frames.append((shutter.currentTime(), old.windowHandle().opacity() == 1.,
                                                 self._unlock_cover is None))

                    shutter.paint = observe_panel
                    assert self._unlock_worker is not None and not self.manager.active
                    waiting = True
                    QTimer.singleShot(10, lambda: self.finish_unlock(old))
                    return
                else:
                    page._legacy()
                    assert self.manager.locator is None
                assert len(report["covers"]) == 2
                assert self.window.isVisible() and (not isValid(old) or not old.isVisible())
                assert not hasattr(self.window, "login_panel")
            except BaseException as error:
                report["error"] = f"{type(error).__name__}: {error}"
            finally:
                if not waiting:
                    self.application.quit()

        def finish_unlock(self, old):
            if self._transitioning:
                QTimer.singleShot(10, lambda: self.finish_unlock(old))
                return
            try:
                assert self.manager.active and len(report["covers"]) == 2
                assert self.window.isVisible() and (not isValid(old) or not old.isVisible())
                assert not hasattr(self.window, "login_panel")
            except BaseException as error:
                report["error"] = f"{type(error).__name__}: {error}"
            finally:
                self.application.quit()

    loading_ui.ProfileLoadingCover = owner_ui.ProfileLoadingCover = ObservedCover
    owner_ui.ProfileLoadingWindow = ObservedUnlockProgress
    owner_ui.ProfileApplication = ObservedOwner
    profile_ui.confirm = lambda *args: True
    desktop.PATHS = RuntimePaths(root, root / "config", root / "models", root / "state")
    desktop.load_agent_feature_config = lambda: None
    desktop.build_application = build
    try:
        report["exit_code"] = desktop.main()
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        manager.lock()
        (root / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    run(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
