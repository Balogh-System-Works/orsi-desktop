"""Panel-local painting for the profile unlock shutter."""

from math import pi, sin

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPixmap, QRegion

from app.ui.motion_runtime import MotionVariantAnimation


def _bezier(x1, x2):
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(QPointF(x1, 0), QPointF(x2, 1), QPointF(1, 1))
    return curve


_EDGE = _bezier(.66, .28)
_SIDES = _bezier(.72, .25)
_GATHER = _bezier(.49, .33)
_SINE = QEasingCurve(QEasingCurve.Type.InOutSine)
_PRESS = QEasingCurve(QEasingCurve.Type.OutQuad)
_DURATION = 528


def _render_form(panel, masks):
    """Keep the original panel pixels in memory, after both credentials have been cleared."""
    page = panel.page
    with QSignalBlocker(page.password), QSignalBlocker(page.recovery):
        try:
            # Let the original edits paint their own mask glyphs, focus, selection
            # and scrolling. Only inert stand-ins exist during this synchronous render.
            for edit, (length, cursor, start, selected) in zip((page.password, page.recovery), masks):
                edit.setText("•" * length)
                if selected and cursor == start:
                    edit.setSelection(start + selected, -selected)
                elif selected:
                    edit.setSelection(start, selected)
                else:
                    edit.setCursorPosition(cursor)
            # Capture only the login rectangle. Qt composites the caret and
            # antialiased glyphs against their actual backgrounds here.
            return panel.window().grab(panel.geometry())
        finally:
            page.password.setText("")
            page.recovery.setText("")


class LoginShutter(MotionVariantAnimation):
    def __init__(self, panel, masks):
        super().__init__(panel)
        self.setStartValue(0.)
        self.setEndValue(float(_DURATION))
        self.setDuration(_DURATION)
        self.valueChanged.connect(panel.update)

        page = panel.page
        self.form = _render_form(panel, masks)
        scale = self.form.devicePixelRatio()
        self.layer = QPixmap(self.form.size())
        self.layer.setDevicePixelRatio(scale)
        viewport = panel.scroll.viewport()
        self.viewport = QRectF(viewport.mapTo(panel, QPoint()), viewport.size())

        def bounds(widget):
            return QRectF(widget.mapTo(panel, QPoint()), widget.size())

        self.heading = bounds(panel.heading)
        self.more = bounds(page.more_button)
        self.action = bounds(page.unlock_button)
        self.field = bounds(page.password)
        self.extras = QRegion(panel.scroll.geometry())
        for rect in (self.heading, self.more, self.action, self.field):
            self.extras -= QRegion(rect.toRect())
        self.tint = panel.surface_color()

    def paint(self, painter, bounds):
        # The motion runtime scales the clock once for all tracks.
        elapsed = self.currentValue()
        if not elapsed:
            painter.drawPixmap(0, 0, self.form)
            return

        def track(start, end, curve=_SINE):
            return curve.valueForProgress(max(0., min(1., (elapsed - start) / (end - start))))

        edge = track(0, 360, _EDGE)
        sides = track(210, _DURATION, _SIDES)
        center = bounds.center()
        width = (bounds.width() - 12 * edge) * (1 - sides)
        # Overlap both axes so the panel never holds on a horizontal line.
        height = bounds.height() * (1 - edge) + 12 * edge * (1 - track(300, _DURATION))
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
            if elapsed < 210:
                self._paint_controls(g, track, center)
        painter.setOpacity(1 - track(240, _DURATION))
        painter.drawPixmap(0, 0, self.layer)

    def _paint_controls(self, g, track, center):
        def piece(rect, opacity, dy):
            if opacity > 0:
                g.save()
                g.setClipRect(rect.translated(0, dy), Qt.ClipOperation.IntersectClip)
                g.setOpacity(opacity)
                g.drawPixmap(QPointF(0, dy), self.form)
                g.restore()

        gather = track(0, 273, _GATHER)
        text = 1 - track(12, 167)
        action = 1 - track(18, 149)
        field = self.field
        dy = (center.y() - field.center().y()) * track(102, 231)
        g.save()
        if text:
            g.save()
            g.setClipRegion(self.extras, Qt.ClipOperation.IntersectClip)
            g.setOpacity(text)
            g.drawPixmap(0, 0, self.form)
            g.restore()
        g.setClipRect(self.viewport, Qt.ClipOperation.IntersectClip)
        # Dissolve the original field before the panel closes around it.
        piece(field, 1 - track(0, 210), dy)
        outside = QPainterPath()
        outside.addRect(self.viewport)
        outside.addRect(QRectF(self.viewport.left(), field.top() + dy, self.viewport.width(), field.height()))
        g.setClipPath(outside, Qt.ClipOperation.IntersectClip)
        piece(self.heading, text, 39 * gather)
        piece(self.more, text ** 1.5, -30 * gather)
        piece(self.action, action, -3 * gather)
        g.setOpacity(.13 * sin(pi * track(0, 141, _PRESS)) * action)
        g.setPen(Qt.PenStyle.NoPen)
        g.setBrush(Qt.GlobalColor.black)
        g.drawRoundedRect(self.action.adjusted(1, 1, -1, -1).translated(0, -3 * gather), 7, 7)
        g.restore()
