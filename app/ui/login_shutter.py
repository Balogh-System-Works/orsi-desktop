"""Panel-local painting for the 352 ms profile unlock shutter."""

from math import pi, sin

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPalette, QPixmap

from app.ui.motion_runtime import MotionVariantAnimation


def _bezier(x1, x2):
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(QPointF(x1, 0), QPointF(x2, 1), QPointF(1, 1))
    return curve


_EDGE = _bezier(.66, .28)
_SIDES = _bezier(.72, .25)
_GATHER = _bezier(.49, .33)
_FIELD = _bezier(.58, .27)
_SINE = QEasingCurve(QEasingCurve.Type.InOutSine)
_PRESS = QEasingCurve(QEasingCurve.Type.OutQuad)
_INK = QEasingCurve(QEasingCurve.Type.OutCubic)
_DURATION = 352


class LoginShutter(MotionVariantAnimation):
    def __init__(self, panel, dots):
        super().__init__(panel)
        self.setStartValue(0.)
        self.setEndValue(float(_DURATION))
        self.setDuration(_DURATION)
        self.valueChanged.connect(panel.update)

        page = panel.page
        # Both secret edits have already been cleared. Never grab the page,
        # recovery options, or a populated edit. Paint synthetic dots separately.
        field = page.password
        field.setPlaceholderText("")
        field.setReadOnly(True)
        self.dots = dots
        self.ink = field.palette().color(QPalette.ColorRole.Text)
        viewport = panel.scroll.viewport()
        self.viewport = QRectF(viewport.mapTo(panel, QPoint()), viewport.size())

        def capture(widget):
            return QRectF(widget.mapTo(panel, QPoint()), widget.size()), widget.grab()

        self.heading = capture(panel.heading)
        self.more = capture(page.more_button)
        self.action = capture(page.unlock_button)
        self.field = capture(field)
        self.extras = [(widget, widget.mapTo(panel, QPoint()))
                       for widget in (page.status, page.more_options) if widget.isVisible()]
        self.tint = panel.surface_color()
        self.accent = self._fill(self.action[1])
        self.field_color = self._fill(self.field[1])
        contrast = max(abs(a - b) for a, b in zip(self.accent.getRgb()[:3], self.tint.getRgb()[:3]))
        self.accent_opacity = min(.14, 12 / max(1, contrast))
        scale = panel.devicePixelRatioF()
        self.layer = QPixmap(panel.size() * scale)
        self.layer.setDevicePixelRatio(scale)

    @staticmethod
    def _fill(pixmap):
        return pixmap.toImage().pixelColor(round(12 * pixmap.devicePixelRatio()), pixmap.height() // 2)

    def paint(self, painter, bounds):
        # The motion runtime scales the clock once. All tracks use preview milliseconds.
        elapsed = self.currentValue()

        def track(start, end, curve=_SINE):
            return curve.valueForProgress(max(0., min(1., (elapsed - start) / (end - start))))

        edge = track(0, 228, _EDGE)
        sides = track(168, _DURATION, _SIDES)
        center = bounds.center()
        width = (bounds.width() - 12 * edge) * (1 - sides)
        height = bounds.height() * (1 - edge) + 4 * edge
        if width < .7:
            return
        shutter = QRectF(0, 0, width, height)
        shutter.moveCenter(center)
        radius = min(16 + 6 * edge, height / 2, width * .16)
        clip = QPainterPath()
        clip.addRoundedRect(shutter, radius, radius)
        self.layer.fill(Qt.GlobalColor.transparent)
        with QPainter(self.layer) as g:
            g.setRenderHint(QPainter.RenderHint.Antialiasing)
            g.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            g.setClipPath(clip)
            g.fillRect(bounds, self.tint)
            self._paint_controls(g, track, center)
        painter.setOpacity(1 - track(280, _DURATION))
        painter.drawPixmap(0, 0, self.layer)

    def _paint_controls(self, g, track, center):
        def piece(control, opacity, dy):
            if opacity > 0:
                rect, pixmap = control
                g.setOpacity(opacity)
                g.drawPixmap(rect.topLeft() + QPointF(0, dy), pixmap)

        gather = track(0, 182, _GATHER)
        text = 1 - track(8, 111)
        action = 1 - track(12, 99)
        field = self.field[0]
        dy = (center.y() - field.center().y()) * track(68, 154)
        g.save()
        g.setClipRect(self.viewport, Qt.ClipOperation.IntersectClip)
        if text and self.extras:
            g.setOpacity(text)
            for widget, pos in self.extras:
                widget.render(g, pos)
        outside = QPainterPath()
        outside.addRect(self.viewport)
        outside.addRect(QRectF(self.viewport.left(), field.top() + dy, self.viewport.width(), field.height()))
        g.setClipPath(outside, Qt.ClipOperation.IntersectClip)
        piece(self.heading, text, 39 * gather)
        piece(self.more, text ** 1.5, -30 * gather)
        piece(self.action, action, -3 * gather)
        g.setOpacity(.13 * sin(pi * track(0, 94, _PRESS)) * action)
        g.setPen(Qt.PenStyle.NoPen)
        g.setBrush(Qt.GlobalColor.black)
        g.drawRoundedRect(self.action[0].adjusted(1, 1, -1, -1).translated(0, -3 * gather), 7, 7)
        g.restore()

        # The field widens to a 12 px inset, then meets the shutter at 4 px.
        close = track(86, 231, _FIELD)
        band = field.adjusted(-24 * close, 24 * close, 24 * close, -24 * close).translated(0, dy)
        path = QPainterPath()
        path.addRoundedRect(band, 8, 8)
        g.save()
        g.setClipPath(path, Qt.ClipOperation.IntersectClip)
        g.setOpacity(1 - .76 * close)
        g.fillRect(band, self.field_color)
        piece(self.field, 1 - track(56, 110), dy)
        g.setPen(Qt.PenStyle.NoPen)
        g.setBrush(self.ink)
        g.setOpacity(1 - track(0, 70, _INK))
        for i in range(self.dots):
            g.drawEllipse(QPointF(field.x() + 16 + 10 * i, band.center().y()), 3, 3)
        g.restore()
        g.setOpacity(self.accent_opacity * close ** 2)
        g.fillRect(g.clipBoundingRect(), self.accent)
