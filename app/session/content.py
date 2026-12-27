"""What a browser shows of a saved message: pictures, notices and code colors.

Everything is read from the same saved message and drawn with the same rules as the window.
"""
from functools import lru_cache
from pathlib import Path
from threading import Lock

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PySide6.QtGui import QColor, QImage, QImageReader, QLinearGradient, QPainter

from app.session.events import SessionError

PREVIEW = QSize(1120, 1120)  # Sharp on a phone's screen, and small enough for a slow connection.
MAX_CODE = 100_000
_ORIGINALS = {b"png": "image/png", b"jpeg": "image/jpeg", b"webp": "image/webp", b"gif": "image/gif"}
_DECODING = Lock()  # A large picture needs much memory, so a page full of them is prepared one by one.
_ASSETS = Path(__file__).parents[1] / "ui" / "assets"
_BACKGROUND, _LOGO = _ASSETS / "o.r.s.i_gui_bck.png", _ASSETS / "bsw_o.png"


def _encoded(image):
    """JPEG unless parts of the picture are transparent."""
    data = QBuffer()
    data.open(QIODevice.OpenModeFlag.WriteOnly)
    clear = image.hasAlphaChannel()
    if image.isNull() or not image.save(data, "PNG" if clear else "JPEG", -1 if clear else 88):
        raise SessionError("unavailable", "This picture could not be prepared.")
    return bytes(data.data()), "image/png" if clear else "image/jpeg"


def picture(content, *, full=False):
    """A saved picture as bytes and media type. The type comes from the content, never from its name."""
    from app.conversation.attachment_processing import MAX_IMAGE_PIXELS
    source = QBuffer()
    source.setData(QByteArray(content))
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    try:
        reader = QImageReader(source)
        reader.setDecideFormatFromContent(True)
        reader.setAutoTransform(True)
        kind, size = bytes(reader.format()), reader.size()
        if size.width() <= 0 or size.height() <= 0 or size.width() * size.height() > MAX_IMAGE_PIXELS:
            raise SessionError("unavailable", "This picture can't be shown.")
        if full and kind in _ORIGINALS:
            return content, _ORIGINALS[kind]
        if not full and (size.width() > PREVIEW.width() or size.height() > PREVIEW.height()):
            reader.setScaledSize(size.scaled(PREVIEW, Qt.AspectRatioMode.KeepAspectRatio))
        with _DECODING:
            return _encoded(reader.read())
    finally:
        source.close()


@lru_cache(maxsize=1)
def background():
    """The default theme's artwork, cropped like the window does and reduced for a phone."""
    image = QImage(str(_BACKGROUND))
    image = image.copy(0, 68, image.width(), image.height() - 68)
    return _encoded(image.scaledToHeight(min(1400, image.height()), Qt.TransformationMode.SmoothTransformation)
                    .convertToFormat(QImage.Format.Format_RGB32))


@lru_cache(maxsize=4)
def icon(side):
    """The logo for a Home Screen. Phones cut the corners off and fill anything transparent, so it covers the whole square."""
    image = QImage(side, side, QImage.Format.Format_RGB32)
    painter = QPainter(image)
    shade = QLinearGradient(0, 0, 0, side)
    shade.setColorAt(0, QColor("#1d2f4b"))
    shade.setColorAt(1, QColor("#05070d"))
    painter.fillRect(image.rect(), shade)
    logo = QImage(str(_LOGO)).scaledToWidth(side // 2, Qt.TransformationMode.SmoothTransformation)
    painter.drawImage((side - logo.width()) // 2, (side - logo.height()) // 2, logo)
    painter.end()
    data = QBuffer()
    data.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(data, "PNG"):
        raise SessionError("unavailable", "This picture could not be prepared.")
    return bytes(data.data()), "image/png"


def code_colors(content):
    """For each code block in order, runs of [length, color, style] in UTF-16 units. Empty means plain."""
    from app.ui.chat import _split_fenced_code
    from app.ui.code_highlighting import code_runs
    blocks = [(language, code) for kind, language, code in _split_fenced_code(content)
              if kind in ("code", "incomplete_code")]
    if sum(len(code) for _, code in blocks) > MAX_CODE:
        return []
    return [code_runs(language, code) for language, code in blocks]


def notice(message):
    """The window's note above an answer that did not finish."""
    from app.ui.chat import incomplete_notice
    if message.role != "assistant" or message.completion is None or not message.completion.incomplete:
        return None
    return str(incomplete_notice(message.completion, message.content))
