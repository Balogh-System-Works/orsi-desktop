"""Public bundled artwork for desktop startup and profile loading."""
from app.ui.localization import ui_text, QWidget

from pathlib import Path
from math import cos, pi
import logging
import os
import subprocess
import sys
from threading import Event, Thread

from PySide6.QtCore import QEasingCurve, QEvent, QEventLoop, QObject, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication)

from app.ui.window_frame import DEFAULT_WINDOW_SIZE, WindowControls, WindowsFrame
from app.settings.motion import SPEEDS
from app.ui.motion_runtime import (MotionPolicy, MotionPropertyAnimation as QPropertyAnimation,
                                   MotionVariantAnimation as QVariantAnimation, motion_policy)


_FADE_IN_MS = 240
_FADE_OUT_MS = 560
_REVEAL_MS = 400
_PAINT_EVENTS = (QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                 | QEventLoop.ProcessEventsFlag.ExcludeSocketNotifiers)
log = logging.getLogger(__name__)


def _policy_snapshot(previous, policy=None):
    source = motion_policy(previous) if policy is None else policy
    return MotionPolicy(source.reduced_motion, source.speed)


_STATES = Qt.WindowState.WindowMinimized | Qt.WindowState.WindowMaximized


def _show_navigation(window):
    if (window is not None and hasattr(window, "app_controls")
            and not getattr(window, "_profile_locked", False) and not getattr(window, "_closing", False)):
        window.app_controls.setEnabled(True)
        window.app_controls.show()


def _paint_reveal(window):
    if window is not None and window.isVisible() and not window.isMinimized():
        window.raise_()
        window.activateWindow()
        QApplication.processEvents(_PAINT_EVENTS)
        window.repaint()
        QApplication.processEvents(_PAINT_EVENTS)


class ProfileBackdrop(QWidget):
    """The bundled artwork already contains the splash's soft focus."""

    def __init__(self, parent=None, flags=Qt.WindowType.Widget):
        super().__init__(parent, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._picture = QPixmap(str(Path(__file__).with_name("assets") / "orsi_start.png"))

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#080d15"))
        if not self._picture.isNull():
            scale = max(self.width() / self._picture.width(), self.height() / self._picture.height())
            width, height = self._picture.width() * scale, self._picture.height() * scale
            target = QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(target, self._picture, QRectF(self._picture.rect()))


class ProfileLoadingWindow(ProfileBackdrop):
    state_changed = Signal(int)
    closed_by_user = Signal()

    def __init__(self, previous=None, *, geometry=None, policy=None, reveal_only=False, login_fade=None):
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
                         | Qt.WindowType.WindowStaysOnTopHint)
        self._window_frame = WindowsFrame(self)
        self.window_controls = WindowControls(self, self)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.close_requested = False
        self._previous = previous
        self._crossfading = login_fade is not None
        if self._crossfading:
            login_fade.valueChanged.connect(self._crossfade_login)
        self._reveal = None
        self._painted = False
        self._motion_policy = _policy_snapshot(previous, policy)
        self._fade_in_ms = 0 if reveal_only else _FADE_IN_MS
        self._fade_out_ms = _REVEAL_MS if reveal_only else _FADE_OUT_MS
        self.setObjectName("profileLoadingWindow")
        self.setWindowTitle(ui_text('O.R.S.I'))
        from app.ui.branding import app_icon
        self.setWindowIcon(app_icon())
        self.setAccessibleName(ui_text('Opening personal profile'))
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        if previous is not None:
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setGeometry(previous.normalGeometry() or previous.geometry())
            self.setWindowState(previous.windowState() & _STATES)
        else:
            self.setGeometry(geometry)
        self._logo = QPixmap(str(Path(__file__).with_name("assets") / "bsw_o.png"))
        self._breath = 0.0
        self.pulse = QVariantAnimation(self)
        self.pulse.setStartValue(0.0)
        self.pulse.setEndValue(1.0)
        self.pulse.setDuration(3200)
        self.pulse.setLoopCount(-1)
        self.pulse.valueChanged.connect(self._pulse_frame)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._window_frame.configure()

    def nativeEvent(self, event_type, message):  # noqa: N802
        frame = getattr(self, "_window_frame", None)
        if frame is not None:
            handled, result = frame.handle(message)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self.window_controls.move(self.width() - self.window_controls.width() - 8, 8)

    def changeEvent(self, event):  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "_reveal"):
            self.window_controls.refresh()
            state = self.windowState() & _STATES
            if self._reveal is not None:
                self._reveal.setWindowState(state)
            elif self._previous is not None and self.isMinimized():
                self._previous.hide()
            self.state_changed.emit(state.value)

    def closeEvent(self, event):  # noqa: N802
        self.close_requested = True
        self.pulse.stop()
        self.closed_by_user.emit()
        if self._previous is not None and self._reveal is None and getattr(self._previous, "_profile_locked", False):
            self._previous.close()
        super().closeEvent(event)

    def prepare_reveal(self, window):
        self._reveal = window
        window.setGeometry(self.normalGeometry() or self.geometry())
        window.setWindowState(self.windowState() & _STATES)

    def _pulse_frame(self, progress):
        self._breath = (1.0 - cos(2.0 * pi * progress)) / 2.0
        self.update()

    def _crossfade_login(self, progress):
        if self.close_requested:
            return
        # Overlap the two fades so the desktop barely shows through even at
        # the midpoint. Raise the splash opacity before lowering the login's.
        self.setWindowOpacity(1. - (1. - progress) ** 3)
        self._previous.setWindowOpacity(1. - progress ** 3)
        if progress == 1.:
            # Reduced motion may have just completed the fade early.
            self._motion_policy = _policy_snapshot(self._previous)

    def present(self, *, paint=True):
        fade_in = self._crossfading or (self._fade_in_ms and not self._motion_policy.reduced_motion)
        self.setWindowOpacity(0. if fade_in else 1.)
        self.show()
        if not self.isMinimized():
            self.raise_()
        self.pulse.start()
        if paint:
            self.ensure_painted()
        if self._crossfading:
            return  # The unlock controller drives both windows without a nested event loop.
        if not self.close_requested and not self.isMinimized():
            self._fade_to(1., self._fade_in_ms)
        else:
            self.setWindowOpacity(1.)

    def ensure_painted(self):
        # Native exposure can lag show(). Keep the login window underneath
        # until the cover has painted, even if unlock finished in the same tick.
        if self.isVisible() and not self.isMinimized() and not self._painted:
            QApplication.processEvents(_PAINT_EVENTS)
            if not self._painted:
                self.repaint()

    def dismiss(self, reveal=None):
        try:
            if self.isVisible() and not self.isMinimized():
                _paint_reveal(reveal)
                self._fade_to(0., self._fade_out_ms)
        finally:
            self.pulse.stop()
            self.hide()
            if not self.close_requested:
                _show_navigation(reveal)

    def _fade_to(self, opacity, duration_ms):
        # Profile composition blocks the UI thread. Finish fading in before it
        # starts, then fade out over the replacement view after it is ready.
        if not duration_ms or self._motion_policy.reduced_motion:
            self.setWindowOpacity(opacity)
            return
        loop = QEventLoop()
        animation = QPropertyAnimation(self, b"windowOpacity", self)
        animation.setDuration(duration_ms)
        animation.setStartValue(self.windowOpacity())
        animation.setEndValue(opacity)
        animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        animation.finished.connect(loop.quit)
        self.closed_by_user.connect(loop.quit)
        application = QApplication.instance()
        application.aboutToQuit.connect(loop.quit)
        try:
            animation.start()
            # Application modality keeps input on the cover during the fade.
            loop.exec()
        finally:
            animation.stop()
            animation.deleteLater()
            application.aboutToQuit.disconnect(loop.quit)
            self.closed_by_user.disconnect(loop.quit)
        self.setWindowOpacity(opacity)

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        self._painted = True
        if not self._logo.isNull():
            painter = QPainter(self)
            side = min(64.0, self.width() * .24, self.height() * .36)
            scale = side / max(self._logo.width(), self._logo.height()) * (.94 + .06 * self._breath)
            width, height = self._logo.width() * scale, self._logo.height() * scale
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.setOpacity(.70 + .30 * self._breath)
            painter.drawPixmap(QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height),
                               self._logo, QRectF(self._logo.rect()))


class ProfileLoadingCover(QObject):
    """Keep the public artwork animating while startup or profile composition blocks Qt."""
    changed = Signal()
    finished = Signal()

    def __init__(self, previous=None, *, policy=None):
        super().__init__(QApplication.instance())
        self._motion_policy = _policy_snapshot(previous, policy)
        self._startup = previous is None
        self._previous = previous
        self._state = Qt.WindowState.WindowNoState
        self._reveal = None
        self.close_requested = False
        self.changed.connect(self._sync_state)
        if previous is not None:
            self.geometry = previous.normalGeometry() or previous.geometry()
            self._state = previous.windowState() & _STATES
        else:
            available = QApplication.primaryScreen().availableGeometry()
            self.geometry = QRect(0, 0, min(DEFAULT_WINDOW_SIZE[0], available.width()),
                                  min(DEFAULT_WINDOW_SIZE[1], available.height()))
            self.geometry.moveCenter(available.center())
        self.process = None
        self.fallback = None
        QApplication.instance().aboutToQuit.connect(self.abort)

    def present(self):
        arguments = [str(value) for value in (self.geometry.x(), self.geometry.y(),
                                              self.geometry.width(), self.geometry.height(),
                                              int(self._motion_policy.reduced_motion), self._motion_policy.speed)]
        if self._startup:
            # Show the artwork immediately, then fade over the first painted window.
            arguments.append("startup")
        elif self._state.value:
            arguments.append(str(self._state.value))
        compiled = getattr(sys, "frozen", False) or "__compiled__" in globals()
        command = [sys.executable, *([] if compiled else ["-m", "app.main"]), "--profile-loading", *arguments]
        ready = Event()
        acknowledged = []
        try:
            from app.runtime.process_environment import EXECUTION, PROFILE, process_environment
            self.process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[2],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, env=process_environment(EXECUTION | PROFILE), creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            process = self.process
            def read_events():
                try:
                    acknowledged.append(process.stdout.readline().strip() == "ready")
                    ready.set()
                    # The UI thread may be composing the desktop. Keep the latest
                    # state for first show, then notify Qt during the reveal.
                    for line in process.stdout:
                        value = line.strip()
                        if value == "close":
                            self.close_requested = True
                        elif value in {"0", "1", "2", "3"}:
                            self._state = Qt.WindowState(int(value))
                        else:
                            continue
                        self.changed.emit()
                except (OSError, ValueError):
                    pass
                finally:
                    ready.set()
                    self.finished.emit()
            self._reader = Thread(target=read_events, daemon=True)
            self._reader.start()
            if not ready.wait(8) or not acknowledged or not acknowledged[0] or self.process.poll() is not None:
                raise RuntimeError("Loading cover unavailable")
            if self._previous is not None:
                self._previous.hide()
        except (OSError, RuntimeError):
            self.abort()
            # A failed presentation helper must never prevent profile access.
            self.fallback = ProfileLoadingWindow(self._previous, geometry=self.geometry, policy=self._motion_policy,
                                                 reveal_only=self._startup)
            self.fallback.present()

    def prepare_reveal(self, window):
        if self.fallback is not None:
            self.fallback.prepare_reveal(window)
            self.close_requested = self.fallback.close_requested
        else:
            self._reveal = window
            window.setGeometry(self.geometry)
            self._sync_state()

    def _sync_state(self):
        if self._reveal is not None:
            if self.close_requested:
                self._reveal.hide()
            elif self._reveal.windowState() & _STATES != self._state:
                self._reveal.setWindowState(self._state)

    def dismiss(self, reveal=None):
        try:
            if self.fallback is not None:
                self.fallback.dismiss(reveal)
                self.close_requested = self.fallback.close_requested
                self.fallback.deleteLater()
                self.fallback = None
            elif self.process is not None:
                _paint_reveal(reveal)
                loop = QEventLoop()
                self.finished.connect(loop.quit)
                timeout = QTimer(loop)
                timeout.setSingleShot(True)
                timeout.timeout.connect(loop.quit)
                try:
                    self.process.stdin.write("fade\n")
                    self.process.stdin.flush()
                    timeout.start(3000)
                    if self._reader.is_alive():
                        loop.exec(_PAINT_EVENTS)
                    self.process.wait(timeout=0.5)
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    log.warning("Loading helper did not exit gracefully (%s).", type(error).__name__)
                finally:
                    self.finished.disconnect(loop.quit)
                    self._sync_state()
                    self._reveal = None
                if not self.close_requested:
                    _show_navigation(reveal)
        finally:
            self.abort()

    def abort(self):
        process, self.process = self.process, None
        if process is not None:
            try:
                if process.poll() is None:
                    try:
                        process.stdin.write("abort\n")
                        process.stdin.flush()
                        process.wait(timeout=0.5)
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        if process.poll() is None:
                            log.warning("Terminating owned loading helper (pid %d).", process.pid)
                            process.terminate()
                            try:
                                process.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                log.warning("Killing owned loading helper (pid %d) after termination timed out.", process.pid)
                                process.kill()
                                process.wait(timeout=2)
            finally:
                try:
                    process.stdin.close()
                finally:
                    process.stdout.close()
        if self.fallback is not None:
            self.fallback.pulse.stop()
            self.fallback.hide()


def run_loading_helper(arguments):
    """Private presentation entrypoint: public assets, geometry and motion flags."""
    if len(arguments) not in (4, 6, 7) or len(arguments) == 7 and arguments[6] not in {"startup", "1", "2", "3"}:
        return 2
    try:
        geometry = QRect(*(int(value) for value in arguments[:4]))
        policy = MotionPolicy()
        if len(arguments) >= 6:
            speed = float(arguments[5])
            if arguments[4] not in ("0", "1") or speed not in SPEEDS:
                return 2
            policy = MotionPolicy(arguments[4] == "1", speed)
    except (ValueError, TypeError, OverflowError):
        return 2
    if not 1 <= geometry.width() <= 32768 or not 1 <= geometry.height() <= 32768:
        return 2
    application = QApplication([sys.argv[0]])
    from app.ui.branding import configure_application
    configure_application(application)
    mode = arguments[6] if len(arguments) == 7 else None
    loading = ProfileLoadingWindow(geometry=geometry, policy=policy, reveal_only=mode == "startup")
    if mode and mode != "startup":
        loading.setWindowState(Qt.WindowState(int(mode)))
    class Commands(QObject):
        received = Signal(str)
    commands = Commands()
    finished = False
    def receive(command):
        nonlocal finished
        if finished:
            return
        finished = True
        if command == "fade":
            loading.dismiss()
        else:
            loading.pulse.stop()
            loading.hide()
        application.quit()
    commands.received.connect(receive)
    def listen():
        line = sys.stdin.readline()
        commands.received.emit(line.strip() if line else "abort")
    Thread(target=listen, daemon=True).start()
    loading.present()
    if finished:
        return 0
    print("ready", flush=True)
    loading.state_changed.connect(lambda state: print(state, flush=True))
    loading.closed_by_user.connect(lambda: print("close", flush=True))
    if loading.close_requested:
        print("close", flush=True)
    elif loading.windowState() & _STATES:
        print((loading.windowState() & _STATES).value, flush=True)
    return application.exec()
