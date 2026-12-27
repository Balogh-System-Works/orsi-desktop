"""Turn the bytes of a picture into something the window can show. Everything stays in memory, no file is written.

Qt reads the common formats. Pillow adds AVIF, JPEG 2000, Photoshop and older ones. The codecs that Windows itself
has add HEIC from phones and the raw files of cameras.
"""
from io import BytesIO
import logging
import os
from typing import NamedTuple

from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader

log = logging.getLogger(__name__)
LARGEST = QSize(4096, 4096)
# Read by Windows first: only it knows HEIC, and the others find no more than a tiny preview in the raw file of a camera.
_SYSTEM = frozenset("heic heif hif jxr wdp jxl dng cr2 cr3 nef arw orf rw2 raf pef srw".split())
SUFFIXES = _SYSTEM | frozenset("""png jpg jpeg jpe jfif gif webp bmp dib ico cur icns svg svgz tif tiff tga pbm pgm ppm pnm xbm xpm wbmp
    avif jp2 j2k jpx jpf psd dds pcx qoi sgi""".split())
_ICONS = {"ico", "icns", "cur"}  # Several sizes in one file. Pillow takes the largest, Qt the first.
_UNSURE = {"tga", "wbmp"}  # Without a signature. Any file could pass for one.
# Named one by one: the readers of Pillow that are left out start other programs or write temporary files.
_PILLOW = ("AVIF", "JPEG2000", "PSD", "DDS", "PCX", "QOI", "SGI", "PNG", "JPEG", "WEBP", "TIFF", "BMP", "GIF", "ICO", "ICNS", "CUR", "PPM", "TGA")


class Picture(NamedTuple):
    image: QImage
    animation: bytes | None = None  # The whole file, if it moves.


def suffix(name):
    return name.rpartition(".")[2].lower() if "." in name else ""


def decode(data, name=""):
    """A Picture no larger than LARGEST, or None if these bytes are not one that can be read here."""
    kind = suffix(name)
    readers = ((_windows, _qt, _pillow) if kind in _SYSTEM else (_pillow, _qt, _windows) if kind in _ICONS
               else (_qt, _pillow, _windows) if kind in SUFFIXES else (_qt,))
    for reader in readers:
        try:
            picture = reader(data, kind)
        except Exception as error:  # Broken files fail in many ways. The next reader may still manage.
            log.info("A picture could not be read by %s (%s).", reader.__name__, type(error).__name__)
            continue
        if picture is not None and not picture.image.isNull():
            return picture
    return None


def _bounded(size):
    return size.scaled(LARGEST, Qt.AspectRatioMode.KeepAspectRatio) if size.width() > LARGEST.width() or size.height() > LARGEST.height() else size


def _qt(data, kind):
    source = QBuffer()
    source.setData(data)
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(source)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    found = bytes(reader.format()).decode("ascii", "replace")
    if not found or found == "pdf" or kind not in SUFFIXES and found in _UNSURE:
        return None
    size = reader.size()
    if size.isValid():
        # A drawing has no pixels of its own, so it is made large enough for a large window.
        wanted = size.scaled(LARGEST / 2, Qt.AspectRatioMode.KeepAspectRatio) if found.startswith("svg") else _bounded(size)
        if wanted != size:
            reader.setScaledSize(wanted)
    moves = reader.supportsAnimation() and reader.imageCount() > 1
    image = reader.read()
    if image.isNull():
        return None
    if _bounded(image.size()) != image.size():  # Not every format can be read at a smaller size.
        image = image.scaled(LARGEST, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return Picture(image, data if moves else None)


def _pillow(data, kind):
    from PIL import Image, ImageOps
    with Image.open(BytesIO(data), formats=_PILLOW) as source:
        source.draft("RGB", (LARGEST.width(), LARGEST.height()))
        source.thumbnail((LARGEST.width(), LARGEST.height()))
        image = ImageOps.exif_transpose(source).convert("RGBA")
    return Picture(QImage(image.tobytes(), image.width, image.height, image.width * 4, QImage.Format.Format_RGBA8888).copy())


def _windows(data, kind):
    """The Windows Imaging Component, with the codecs installed on this computer."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import POINTER, byref, c_double, c_int, c_uint, c_void_p
    from uuid import UUID
    ole = ctypes.OleDLL("ole32")

    def guid(text):
        return ctypes.create_string_buffer(UUID(text).bytes_le, 16)

    def call(this, index, *arguments):
        """Method number index of a COM object. A failure raises OSError."""
        types = [kind for kind, _ in arguments]
        ctypes.WINFUNCTYPE(ctypes.HRESULT, *types)(index, "method")(this, *(value for _, value in arguments))

    objects = []

    def made(this, index, *arguments):
        result = c_void_p()
        call(this, index, *arguments, (POINTER(c_void_p), byref(result)))
        objects.append(result)
        return result

    ready = ctypes.WinDLL("ole32").CoInitializeEx(None, 0) >= 0  # Not needed again on a thread that was set up differently.
    try:
        factory = c_void_p()
        ole.CoCreateInstance(guid("cacaf262-9370-4615-a13b-9f5539da4c0a"), None, 1,
                             guid("ec5ec8a9-c395-4314-9c77-54d7a935ff70"), byref(factory))
        objects.append(factory)
        stream = made(factory, 14)
        call(stream, 16, (ctypes.c_char_p, data), (c_uint, len(data)))  # InitializeFromMemory, without a copy.
        decoder = made(factory, 4, (c_void_p, stream), (c_void_p, None), (c_uint, 0))
        shown = made(decoder, 13, (c_uint, 0))
        width, height = c_uint(), c_uint()
        call(shown, 3, (POINTER(c_uint), byref(width)), (POINTER(c_uint), byref(height)))
        size = QSize(width.value, height.value)
        if _bounded(size) != size:
            size = _bounded(size)
            scaler = made(factory, 11)
            call(scaler, 8, (c_void_p, shown), (c_uint, size.width()), (c_uint, size.height()), (c_int, 3))
            shown = scaler
        converter = made(factory, 10)
        call(converter, 8, (c_void_p, shown), (c_void_p, ctypes.addressof(pixels := guid("6fddc324-4e03-4bfe-b185-3d77768dc910"))),
             (c_int, 0), (c_void_p, None), (c_double, 0.), (c_int, 0))
        stride = size.width() * 4
        content = ctypes.create_string_buffer(stride * size.height())
        call(converter, 7, (c_void_p, None), (c_uint, stride), (c_uint, len(content)), (c_void_p, ctypes.addressof(content)))
        del pixels
        return Picture(QImage(content, size.width(), size.height(), stride, QImage.Format.Format_ARGB32_Premultiplied).copy())
    finally:
        for item in reversed(objects):
            ctypes.WINFUNCTYPE(ctypes.c_ulong)(2, "Release")(item)
        if ready:
            ctypes.WinDLL("ole32").CoUninitialize()
