"""Smooth, alpha-aware blur for themed backdrop surfaces."""

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QGraphicsBlurEffect, QGraphicsPixmapItem

from app.ui.theme_runtime import controller_for


_WINDOW_SAMPLE_SIZE = QSize(1280, 900)


def _theme_identity(widget):
    controller = controller_for(widget)
    return controller.current.identity if controller is not None else None


def uses_smooth_backdrop(widget):
    return _theme_identity(widget) == "conformist"


class TranscriptFragment(QGraphicsPixmapItem):
    """Limit Qt's blur buffer to the painted part of a transcript snapshot."""

    def __init__(self, pixmap):
        from PIL import Image

        super().__init__(pixmap)
        image = pixmap.toImage()
        if image.depth() != 32:
            self._bounds = super().boundingRect()
            return
        # Test all four bytes so the scan works on native premultiplied pixels
        # without a full-frame channel conversion or a byte-order assumption.
        pixels = Image.frombuffer("RGBA", (image.width(), image.height()), image.constBits(),
                                  "raw", "RGBA", image.bytesPerLine(), 1)
        bounds = pixels.getbbox(alpha_only=False)
        self._bounds = QRectF()
        if bounds:
            # Keep the original pixmap origin and Qt's two-pixel blur sampling
            # grid. The effect adds its own spill margin around these bounds.
            left, top, right, bottom = bounds
            step = 2 * pixmap.devicePixelRatio()
            grid = QRectF(left / step, top / step, (right - left) / step,
                          (bottom - top) / step).toAlignedRect()
            self._bounds = QRectF(grid.topLeft() * 2, grid.size() * 2)

    def boundingRect(self):  # noqa: N802
        return self._bounds


def gaussian_backdrop(source: QPixmap, radius: float) -> QPixmap:
    if source.isNull() or radius <= 0:
        return source

    from PIL import Image, ImageFilter

    scale = source.devicePixelRatio()
    # Filter premultiplied channels so transparent transcript pixels do not
    # acquire dark fringes. The filter extends edge pixels at the image bounds.
    pixel_format = QImage.Format.Format_RGBA8888_Premultiplied
    image = source.toImage().convertToFormat(pixel_format)
    width, height = image.width(), image.height()
    pixels = Image.frombuffer("RGBA", (width, height), image.constBits(),
                              "raw", "RGBA", image.bytesPerLine(), 1)
    # Match the visual width of the existing blur, expressed as Gaussian sigma.
    blurred = pixels.filter(ImageFilter.GaussianBlur(radius * scale / 2))
    result = QImage(blurred.tobytes(), width, height, pixel_format).copy()
    result.setDevicePixelRatio(scale)
    return QPixmap.fromImage(result)


class BackdropBlurEffect(QGraphicsBlurEffect):
    """Keep a widget backdrop live while Settings or profile login is open."""

    def __init__(self, source, radius, *, smooth=False, smooth_radii=None):
        super().__init__(source)
        self.setBlurRadius(radius)
        self.setBlurHints(QGraphicsBlurEffect.BlurHint.QualityHint)
        self._smooth = smooth
        self._smooth_radii = smooth_radii or {}
        self._blurred_source = None

    def draw(self, painter):
        radius = self.blurRadius()
        if not self._smooth:
            theme = _theme_identity(self.parent())
            if theme != "conformist":
                radius = self._smooth_radii.get(theme)
        if radius is None:
            self._blurred_source = None
            super().draw(painter)
            return

        offset = QPoint()
        source = self.sourcePixmap(Qt.CoordinateSystem.LogicalCoordinates, offset,
                                   self.PixmapPadMode.NoPad)
        if source.isNull():
            return
        # A broad blur needs less detail than the foreground. Bound the
        # filter's work at high DPI and keep its spread in logical pixels.
        sample = source
        if source.width() > _WINDOW_SAMPLE_SIZE.width() or source.height() > _WINDOW_SAMPLE_SIZE.height():
            sample = source.scaled(_WINDOW_SAMPLE_SIZE, Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
        radius *= sample.width() / source.width()
        # Qt can recapture identical content with a new cache key when the
        # foreground repaints. Compare the sampled pixels to reuse the blur.
        key = (radius, sample.devicePixelRatio(), sample.toImage())
        if self._blurred_source is None or self._blurred_source[0] != key:
            self._blurred_source = (key, gaussian_backdrop(sample, radius))
        blurred = self._blurred_source[1]
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(QRectF(QPointF(offset), source.deviceIndependentSize()), blurred, QRectF(blurred.rect()))
        painter.restore()
