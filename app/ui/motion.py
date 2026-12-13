"""Small presentation animations that leave layout and input ownership intact."""
from math import ceil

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
    """Ease wheel detents or spread them over a few frames in the transcript."""

    started = Signal()
    finished = Signal()

    def __init__(self, area, *, pace_wheel=False):
        super().__init__(area)
        self.area = area
        self._paced_bar = area.verticalScrollBar() if pace_wheel else None
        if pace_wheel:
            self._frames = []
            self._timer = QTimer(self)
            self._timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._timer.timeout.connect(self._advance)
        self._animations = {}
        self._targets = {}
        if isinstance(area, QAbstractItemView):
            area.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            area.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        for bar in (area.verticalScrollBar(), area.horizontalScrollBar()):
            bar.sliderPressed.connect(self.stop)
            bar.actionTriggered.connect(self.stop)
            bar.rangeChanged.connect(lambda low, high, current=bar: self._range_changed(current, low, high))
            if bar is self._paced_bar:
                continue
            animation = QPropertyAnimation(bar, b"value", self)
            animation.setDuration(150)
            animation.setEasingCurve(QEasingCurve.Type.OutCubic)
            animation.finished.connect(self.finished)
            self._animations[bar] = animation
        area.viewport().installEventFilter(self)

    def stop(self, *_):
        if self._paced_bar is not None:
            self._timer.stop()
            self._frames.clear()
        for animation in self._animations.values():
            animation.stop()
        self._targets.clear()

    def _pace(self, distance, duration):
        # Approximate whole display intervals, targeting at most 120 Hz.
        # Add each notch to the next few frames without restarting the clock
        # or delaying the distance already scheduled by previous notches.
        if not self._timer.isActive():
            hz = self.area.screen().refreshRate() or 60
            self._timer.setInterval(round(1000 * ceil(hz / 120) / hz))
        # About four frames at 60 Hz. Keep at least one intermediate step
        # even at faster motion settings. Reduced motion bypasses this path.
        count = max(2, round(duration / self._timer.interval()))
        self._frames.extend([0.] * max(0, count - len(self._frames)))
        for index in range(count):
            self._frames[index] += distance / count
        if not self._timer.isActive():
            self._timer.start()
            self._advance()

    def _advance(self):
        bar = self._paced_bar
        self._frames.pop(0)
        if motion_policy(self).reduced_motion:
            self._frames.clear()
        # Round only the displayed position. The final step lands exactly on
        # the accumulated target, even when the frame distances are fractional.
        bar.setValue(round(self._targets[bar] - sum(self._frames)))
        if not self._frames:
            self._timer.stop()
            self.finished.emit()

    def _range_changed(self, bar, low, high):
        if bar not in self._targets:
            return
        previous = self._targets[bar]
        target = max(low, min(high, previous))
        self._targets[bar] = target
        if bar is not self._paced_bar:
            self._animations[bar].setEndValue(round(target))
        elif self._frames and target != previous:
            # A shrinking composer can shorten the remaining distance.
            remaining = target - max(low, min(high, bar.value()))
            self._frames = [remaining / len(self._frames)] * len(self._frames)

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
        paced = bar is self._paced_bar
        if paced:
            # Wheel deltas have the opposite sign to scrollbar movement.
            # Reverse from the visible position, discarding unpainted steps.
            if self._frames and (not pixel.isNull() or delta * self._frames[0] > 0):
                self.stop()
            running = self._timer.isActive()
        else:
            animation = self._animations[bar]
            running = animation.state() == QPropertyAnimation.State.Running
        saved = self._targets.get(bar, bar.value())
        current = saved if pixel.isNull() and (running or round(saved) == bar.value()) else bar.value()
        distance = delta if not pixel.isNull() else delta / 120 * bar.singleStep() * QApplication.wheelScrollLines()
        target = max(bar.minimum(), min(bar.maximum(), current - distance))
        if target == bar.value() and not running:
            return False
        if paced and running and target == current:
            event.accept()  # Already heading to the edge. Don't extend the timer.
            return True
        self.started.emit()
        self._targets[bar] = target
        if paced:
            duration = motion_policy(self).duration(66)
            if duration and pixel.isNull() and (abs(delta) >= 120 or running):
                self._pace(target - current, duration)
                event.accept()
                return True
            if running:
                self._timer.stop()
                self._frames.clear()
        else:
            animation.stop()
        if not pixel.isNull() or paced:
            bar.setValue(round(target))
            self.finished.emit()
        else:
            animation.setStartValue(bar.value())
            animation.setEndValue(round(target))
            animation.start()
        event.accept()
        return True


def install_smooth_scroll(area, *, pace_wheel=False):
    existing = getattr(area, "smooth_scroll", None)
    if existing is None:
        existing = area.smooth_scroll = SmoothScroll(area, pace_wheel=pace_wheel)
    return existing
