"""Small presentation animations that leave layout and input ownership intact."""
from dataclasses import dataclass
from time import perf_counter

from app.ui.localization import ui_text, QPlainTextEdit

from PySide6.QtCore import QEasingCurve, QEvent, QObject, Qt, QTimer, Signal
from app.ui.motion_runtime import MotionPropertyAnimation as QPropertyAnimation, motion_policy
from PySide6.QtWidgets import (QApplication, QAbstractItemView, QFileDialog)


class OpeningFade(QObject):
    """Fade a Qt-owned window without changing its final geometry or focus."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.animation = QPropertyAnimation(window, b"windowOpacity", self)
        self.animation.setDuration(180)
        self.animation.setStartValue(0.)
        self.animation.setEndValue(1.)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        window.setWindowOpacity(0.)
        window.installEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.Show:
            self.animation.stop()
            self.window.setWindowOpacity(0.)
            self.animation.start()
        elif event.type() == QEvent.Type.Hide:
            self.animation.stop()
            self.window.setWindowOpacity(1.)
        return False


def create_attachment_file_dialog(parent, *, cloud, name_filter):
    # Keep a plain QFileDialog: Qt subclasses can disable the native OS picker.
    dialog = QFileDialog(parent)
    dialog.setWindowTitle(ui_text('Attach images or files') if cloud else ui_text('Attach an image or file'))
    dialog.setNameFilter(name_filter)
    dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
    dialog.setFileMode(QFileDialog.FileMode.ExistingFiles if cloud else QFileDialog.FileMode.ExistingFile)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    return dialog


def create_directory_dialog(parent, directory=None):
    dialog = QFileDialog(parent)
    dialog.setWindowTitle(ui_text('Choose working folder'))
    dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
    dialog.setFileMode(QFileDialog.FileMode.Directory)
    dialog.setOption(QFileDialog.Option.ShowDirsOnly)
    if directory is not None:
        dialog.setDirectory(str(directory))
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    return dialog


class SmoothScroll(QObject):
    """Ease wheel detents; keep pixel/trackpad motion and manual dragging direct."""

    started = Signal()
    finished = Signal()

    def __init__(self, area):
        super().__init__(area)
        self.area = area
        self._animations = {}
        self._targets = {}
        if isinstance(area, QAbstractItemView):
            area.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            area.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        for bar in (area.verticalScrollBar(), area.horizontalScrollBar()):
            animation = QPropertyAnimation(bar, b"value", self)
            animation.setDuration(150)
            animation.setEasingCurve(QEasingCurve.Type.OutCubic)
            animation.finished.connect(self.finished)
            self._animations[bar] = animation
            bar.sliderPressed.connect(self.stop)
            bar.actionTriggered.connect(self.stop)
            bar.rangeChanged.connect(lambda low, high, current=bar: self._range_changed(current, low, high))
        area.viewport().installEventFilter(self)

    def stop(self, *_):
        for animation in self._animations.values():
            animation.stop()
        self._targets.clear()

    def _range_changed(self, bar, low, high):
        if bar in self._targets:
            target = max(low, min(high, self._targets[bar]))
            self._targets[bar] = target
            self._animations[bar].setEndValue(round(target))

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.Hide:
            self.stop()
        elif event.type() == QEvent.Type.Wheel:
            return self.wheel(event)
        return False

    def wheel(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.stop()
            return False  # Preserve editor zoom and other native shortcuts.
        pixel, angle = event.pixelDelta(), event.angleDelta()
        if not pixel.isNull() and isinstance(self.area, QPlainTextEdit):
            self.stop()
            return False  # Its vertical range uses lines; Qt owns pixel accumulation.
        horizontal = (bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                      or abs(angle.x()) > abs(angle.y()) or abs(pixel.x()) > abs(pixel.y()))
        bar = self.area.horizontalScrollBar() if horizontal else self.area.verticalScrollBar()
        if not horizontal and bar.maximum() <= bar.minimum() and self.area.horizontalScrollBar().maximum() > 0:
            bar = self.area.horizontalScrollBar()
        if bar.maximum() <= bar.minimum():
            return False  # Let nested views propagate scrolling to the chat.
        delta = (pixel.x() if horizontal and pixel.x() else pixel.y()) if not pixel.isNull() else (
            angle.x() if horizontal and angle.x() else angle.y())
        if not delta:
            return False
        animation = self._animations[bar]
        running = animation.state() == QPropertyAnimation.State.Running
        saved = self._targets.get(bar, bar.value())
        current = saved if pixel.isNull() and (running or round(saved) == bar.value()) else bar.value()
        distance = delta if not pixel.isNull() else delta / 120 * bar.singleStep() * QApplication.wheelScrollLines()
        target = max(bar.minimum(), min(bar.maximum(), current - distance))
        if target == bar.value() and not running:
            return False
        self.started.emit()
        animation.stop()
        self._targets[bar] = target
        if not pixel.isNull():
            bar.setValue(round(target))
            self.finished.emit()
        else:
            animation.setStartValue(bar.value())
            animation.setEndValue(round(target))
            animation.start()
        event.accept()
        return True


def install_smooth_scroll(area):
    existing = getattr(area, "smooth_scroll", None)
    if existing is None:
        existing = area.smooth_scroll = SmoothScroll(area)
    return existing


@dataclass(frozen=True)
class _WheelCurve:
    """Cubic Hermite interpolation with a moving start and a stationary end."""

    start: float
    duration: float
    origin: float
    target: float
    velocity: float

    def sample(self, now):
        t = min(1., max(0., (now - self.start) / self.duration))
        distance = self.target - self.origin
        position = self.origin + distance * t * t * (3 - 2 * t)
        position += self.velocity * self.duration * t * (1 - t) ** 2
        speed = 6 * distance * t * (1 - t) / self.duration
        speed += self.velocity * (1 - t) * (1 - 3 * t)
        return position, speed


class ConversationScroll(QObject):
    """Retarget one continuous vertical wheel gesture on the live transcript."""

    started = Signal()
    finished = Signal()

    def __init__(self, area):
        super().__init__(area)
        self.bar = area.verticalScrollBar()
        self._curve = None
        self._remainder = 0.
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._advance)
        self.bar.sliderPressed.connect(self.stop)
        self.bar.actionTriggered.connect(self.stop)
        self.bar.rangeChanged.connect(self._range_changed)

    def stop(self, *_):
        self._timer.stop()
        self._curve = None
        self._remainder = 0.

    def _range_changed(self, low, high):
        if self._curve is not None and not low <= self._curve.target <= high:
            # Range changes arrive before Qt clamps the scrollbar value.
            target = max(low, min(high, self._curve.target))
            if not low <= self.bar.value() <= high:
                self.stop()
                self.bar.setValue(target)
                self.finished.emit()
            else:
                self._move_to(target)

    def _move_to(self, target):
        # On the bundled Windows Python 3.12, monotonic() can advance in
        # 15.6 ms jumps. Sample a high-resolution clock for each display frame.
        now = perf_counter()
        if self._curve is None:
            position, speed = self.bar.value(), 0.
        else:
            position, speed = self._curve.sample(now)
        distance = target - position
        # Shorten the catch-up time for a rapid roll. Bound the incoming
        # slope so a shorter destination cannot cause an overshoot.
        milliseconds = min(200, max(100, 200 - (abs(distance) - 120) / 3.6))
        duration = motion_policy(self).duration(round(milliseconds)) / 1000
        if not duration or abs(distance) < 1:
            self.stop()
            self.bar.setValue(round(target))
            self.finished.emit()
            return
        slope = min(2.5, max(0., speed * duration / distance))
        if self._curve is None:
            # Give the first frame a small head start, including on reversal.
            now -= min(.012, duration / 10)
            refresh = self.bar.screen().refreshRate() or 60
            self._timer.start(max(6, round(1000 / refresh)))
        self._curve = _WheelCurve(now, duration, position, target, slope * distance / duration)
        self._advance()

    def _advance(self):
        curve = self._curve
        now = perf_counter()
        if now >= curve.start + curve.duration or motion_policy(self).reduced_motion:
            self.stop()
            self.bar.setValue(round(curve.target))
            self.finished.emit()
        else:
            position, _ = curve.sample(now)
            self.bar.setValue(round(position))

    def wheel(self, event):
        pixel = event.pixelDelta()
        delta = pixel if not pixel.isNull() else event.angleDelta()
        if (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
                or abs(delta.x()) > abs(delta.y()) or not delta.y()):
            return False
        bar = self.bar
        direct = not pixel.isNull() or abs(delta.y()) < 120
        # Windows browsers scroll about 100 logical pixels at three lines
        # per notch. Keep the system line count and native pixel distances.
        step = min(bar.pageStep(), QApplication.wheelScrollLines() * 100 / 3)
        distance = -pixel.y() if not pixel.isNull() else -delta.y() * step / 120
        if self._curve and (direct or distance * (self._curve.target - bar.value()) <= 0):
            self.stop()
        base = self._curve.target if self._curve else bar.value()
        if pixel.isNull():
            distance += self._remainder
        self._remainder = 0.
        target = max(bar.minimum(), min(bar.maximum(), base + distance))
        if target == base and self._curve is None:
            return False
        event.accept()
        if target != base:
            self.started.emit()
            if direct:
                self._remainder = target - round(target)
                bar.setValue(round(target))
                self.finished.emit()
            else:
                self._move_to(target)
        return True
