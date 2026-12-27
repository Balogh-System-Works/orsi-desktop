"""The user's private area: look at the files in it, copy files in, export copies, delete them and hide the area."""
import logging
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QRect, QSignalBlocker, Qt, QThread, Signal, Slot
from PySide6.QtGui import QMovie, QPainter, QTextOption
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QMenu, QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QStackedWidget, QVBoxLayout)

from app.runtime.cancellation import CancellationSource, TaskCancelled
from app.ui.image_decoding import SUFFIXES, decode, suffix
from app.ui.localization import ui_extra, ui_text
from app.ui.motion_runtime import motion_policy
from app.ui.personal_profile import confirm
from app.ui.settings_style import DEPLOYMENT_DIALOG_GRADIENT
from app.ui.theme_runtime import apply_theme_style
from app.vault.private_files import CopyStopped, PrivateFileError
from app.vault.profiles import public_error
from app.vault.types import VaultError

log = logging.getLogger(__name__)
_PREVIEW_BYTES, _PREVIEW_CHARS, _PICTURE_BYTES = 8 * 1024 * 1024, 500_000, 512 * 1024 * 1024

_STYLE = f"QDialog#privateDialog {{background:{DEPLOYMENT_DIALOG_GRADIENT};}}" + """
QLabel {color:#dce2ee; background:transparent; font-size:14px;}
QLabel#privateTitle {font-size:20px; font-weight:500;}
QLabel#privateDetail {color:#a6aebe; font-size:12px;}
QListWidget, QPlainTextEdit {color:#eeeeef; background:#292d36; border:1px solid #4b505d; border-radius:6px; padding:6px;}
QFrame#privatePicture {background:#292d36; border:none; border-radius:6px; padding:6px;}
QListWidget {outline:none;}
QPlainTextEdit {font-family:Consolas, "DejaVu Sans Mono", monospace; font-size:14px; padding:6px 8px;}
QListWidget::item {padding:6px; border-radius:4px;}
QListWidget::item:selected {background:#2d4059; color:#eeeeef;}
QSplitter::handle {background:transparent;}
QPushButton {color:#dce2ee; background:#243247; border:1px solid #40536d; border-radius:6px; padding:6px 14px;}
QPushButton:hover {background:#2d4059;}
QPushButton:focus {border:1px solid #91bfe0;}
QPushButton:disabled {color:#8c90a0; border-color:#3c4150;}
QMenu {color:#dce2ee; background:#252830; border:1px solid #414550; padding:6px;}
QMenu::item {padding:6px 16px;}
QMenu::item:selected {background:#3e424d;}
QProgressBar {color:#dce2ee; background:#292d36; border:1px solid #4b505d; border-radius:6px; text-align:center;}
QProgressBar::chunk {background:#3b5675; border-radius:5px;}
"""


def _size(count):
    for unit, power in (("GB", 3), ("MB", 2), ("KB", 1)):
        if count >= 1024 ** power:
            return f"{count / 1024 ** power:.1f} {unit}"
    return f"{count} B"


class _Work(QThread):
    """One slow action, off the interface thread. Its error, if any, is kept for the window."""
    progress = Signal(int)

    def __init__(self, parent, action, total):
        super().__init__(parent)
        self._action, self._total, self._done = action, total, 0
        self.cancellation = CancellationSource()
        self.result = self.error = None

    def run(self):
        try:
            self.result = self._action(self.cancellation.token, self._report)
        except Exception as error:
            self.error = error

    def _report(self, count):
        self._done += count
        self.progress.emit(min(1000, self._done * 1000 // max(1, self._total)))


class _Picture(QFrame):
    """A picture as large as fits, but never larger than it is. Only in memory."""
    def __init__(self):
        super().__init__()
        self.setObjectName("privatePicture")
        self._image = self._movie = self._source = None

    def show_picture(self, picture, name):
        self.clear()
        self._image = picture.image
        self.setAccessibleName(name)
        if picture.animation is not None and not motion_policy(self).reduced_motion:
            self._source = QBuffer(self)
            self._source.setData(picture.animation)
            self._source.open(QIODevice.OpenModeFlag.ReadOnly)
            self._movie = QMovie(self._source, b"", self)
            self._movie.frameChanged.connect(lambda _: self.update())
            self._movie.start()
        self.update()

    def clear(self):
        for item in (self._movie, self._source):
            if item is not None:
                item.stop() if item is self._movie else item.close()
                item.deleteLater()
        self._image = self._movie = self._source = None
        self.setAccessibleName("")
        self.update()

    def shown(self):
        """The picture of this moment, or None."""
        frame = self._movie.currentImage() if self._movie is not None else None
        return self._image if frame is None or frame.isNull() else frame

    def place(self, image):
        area, ratio = self.contentsRect(), self.devicePixelRatioF()
        size = image.size() / ratio
        if size.width() > area.width() or size.height() > area.height():
            size = image.size().scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio)
        place = QRect(area.topLeft(), size)
        place.moveCenter(area.center())
        return place

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        image = self.shown()
        if image is None:
            return
        place = self.place(image)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if image.hasAlphaChannel():  # Both dark and light drawings stay visible on gray squares.
            painter.fillRect(place, Qt.GlobalColor.gray)
            painter.setClipRect(place)
            for row, top in enumerate(range(place.top(), place.bottom() + 1, 10)):
                for left in range(place.left() + row % 2 * 10, place.right() + 1, 20):
                    painter.fillRect(left, top, 10, 10, Qt.GlobalColor.darkGray)
        # Scaled first: drawing a large picture directly at a much smaller size makes its edges rough.
        wanted = place.size() * self.devicePixelRatioF()
        painter.drawImage(place, image if image.size() == wanted else image.scaled(
            wanted, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation))


class PrivateFilesDialog(QDialog):
    def __init__(self, parent, files):
        super().__init__(parent)
        self._files = files
        self._work = None
        self._looking = self._wanted = None  # The picture that is being opened, and the one to show.
        self._closing = False
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("privateDialog")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)  # For a larger look at a picture.
        self.setWindowTitle(ui_extra("Private area"))
        self.resize(860, 620)
        self.setMinimumSize(680, 400)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        heading = QLabel(ui_extra("Private area"))
        heading.setObjectName("privateTitle")
        layout.addWidget(heading)
        detail = QLabel(ui_extra("These files exist only in your encrypted profile and can't be opened while it is locked. "
                                 "Ask O.R.S.I. to build something privately, or copy your own files in. The originals stay where they are. To run or share a private file, export a copy."))
        detail.setWordWrap(True)
        layout.addWidget(detail)
        split = QSplitter()
        self.list = QListWidget()
        self.list.setAccessibleName(ui_extra("Private files"))
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.list.itemSelectionChanged.connect(self._show)
        split.addWidget(self.list)
        self.body = QPlainTextEdit()
        self.body.setReadOnly(True)
        self.body.setAccessibleName(ui_extra("Private file contents"))
        self.body.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.body.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.picture = _Picture()
        self.contents = QStackedWidget()
        self.contents.addWidget(self.body)
        self.contents.addWidget(self.picture)
        split.addWidget(self.contents)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)
        split.setChildrenCollapsible(False)
        layout.addWidget(split, 1)
        self.notice = QLabel()
        self.notice.setObjectName("privateDetail")
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setAccessibleName(ui_extra("Progress"))
        self.progress.hide()
        layout.addWidget(self.progress)
        bottom = QHBoxLayout()
        self.copy_button = self._button(bottom, ui_extra("Copy in"), lambda: None)
        menu = QMenu(self.copy_button)
        menu.addAction(ui_extra("Files…"), self.copy_files)
        menu.addAction(ui_extra("A folder…"), self.copy_folder)
        self.copy_button.setMenu(menu)
        self.export_button = self._button(bottom, ui_extra("Export copies…"), self.export)
        self.delete_button = self._button(bottom, ui_extra("Delete…"), self.delete)
        bottom.addStretch()
        self.hide_button = self._button(bottom, "", self.toggle_hidden)
        self.stop_button = self._button(bottom, ui_extra("Stop"), self.stop)
        self.stop_button.hide()
        self.close_button = self._button(bottom, ui_extra("Close"), self.reject)
        layout.addLayout(bottom)
        apply_theme_style(self, _STYLE)
        self._release = files.session.register(stop=self.stop, drain=self._drain, clear=self._locked)
        self.finished.connect(self._clear)
        self._attempt(self.reload)

    @staticmethod
    def _button(layout, name, action):
        button = QPushButton(name)
        button.setAutoDefault(False)
        button.clicked.connect(lambda: action())
        layout.addWidget(button)
        return button

    def _attempt(self, action):
        """Run one action. Errors have fixed texts without content."""
        try:
            action()
        except (PrivateFileError, VaultError, OSError) as error:
            self.notice.setText(self._reason(error))

    @staticmethod
    def _reason(error):
        if isinstance(error, PrivateFileError):
            return f"{ui_extra(str(error))} ({error.file})" if error.file else str(ui_extra(str(error)))
        log.warning("A private file action failed (%s).", type(error).__name__)
        return str(ui_text(public_error(error)))

    def _start(self, action, done, *, total=1):
        """Run action(token, report) in the background, then done(result, error) here unless the profile was locked."""
        self._work, self._done = _Work(self, action, total), done
        work = self._work
        work.progress.connect(self.progress.setValue)
        work.finished.connect(self._finished)
        self.progress.setValue(0)
        self.progress.show()
        self.stop_button.setEnabled(True)
        self._sync()
        work.start()

    @Slot()
    def _finished(self):
        work, self._work = self._work, None
        if work is None:
            return  # The profile was locked in the meantime.
        self.progress.hide()
        self._attempt(self.reload)
        self._done(work.result, work.error)
        work.deleteLater()
        if self._closing:
            self.reject()

    def stop(self):
        if self._work is not None:
            self._work.cancellation.cancel()
            self.stop_button.setEnabled(False)

    def _drain(self):
        for work in (self._work, self._looking):
            if work is not None:
                work.wait()

    def reject(self):
        if self._work is not None:  # Stop first, and close when the current file is safe.
            self._closing = True
            self.stop()
            return
        super().reject()

    def _sync(self):
        busy, names = self._work is not None, self._selected()
        self.export_button.setEnabled(bool(names) and not busy)
        self.delete_button.setEnabled(bool(names) and not busy)
        for button in (self.copy_button, self.hide_button):
            button.setEnabled(not busy)
        self.stop_button.setVisible(busy)

    def _selected(self):
        return [item.data(Qt.ItemDataRole.UserRole) for item in self.list.selectedItems()]

    def _empty_list(self):
        with QSignalBlocker(self.list):  # Otherwise the file that was selected is opened once more.
            self.list.clear()

    def reload(self):
        self._empty_list()
        for file in self._files.entries():
            item = QListWidgetItem(f"{file.name}  ·  {_size(file.size)}")
            item.setData(Qt.ItemDataRole.UserRole, file.name)
            item.setToolTip(file.name)
            self.list.addItem(item)
        self.hide_button.setText(ui_extra("Stop hiding") if self._files.hidden else ui_extra("Hide this area"))
        self._show()

    def _show(self):
        names = self._selected()
        self._sync()
        self._wanted = None
        self.picture.clear()
        self.contents.setCurrentWidget(self.body)
        self.body.clear()
        if len(names) == 1:
            self._attempt(lambda: self._preview(names[0]))
        elif not self.list.count():
            self.body.setPlaceholderText(ui_extra("Nothing here yet."))
        else:
            self.body.setPlaceholderText(ui_extra("Select a file to see it."))

    def _preview(self, name):
        image = suffix(name) in SUFFIXES
        if self._files.size(name) > (_PICTURE_BYTES if image else _PREVIEW_BYTES):
            self.body.setPlaceholderText(ui_extra("This file is too large for a preview. Export a copy to open it."))
            return
        if image:
            self._look(name)
            return
        data = self._files.read(name)[2]
        if b"\0" in data:  # Not text, but perhaps a picture without its usual ending.
            self._look(name)
            return
        self._show_text(data)

    def _look(self, name):
        """Open a picture in the background. Only the last one that was selected is shown."""
        self._wanted = name
        self.body.setPlaceholderText(ui_text("Opening image…"))
        if self._looking is not None:
            return  # The next one starts when this one is done.

        def opened(token, report):
            data = self._files.read(name)[2]
            return data if (picture := decode(data, name)) is None else picture
        self._looking = _Work(self, opened, 1)
        self._looking.name = name
        self._looking.finished.connect(self._looked)
        self._looking.start()

    @Slot()
    def _looked(self):
        work, self._looking = self._looking, None
        if work is None:
            return  # The profile was locked or the window closed in the meantime.
        name, result, error, wanted = work.name, work.result, work.error, self._wanted
        work.result = None
        work.deleteLater()
        if wanted != name:
            if wanted is not None:
                self._look(wanted)
            return
        if error is not None:
            self.body.setPlaceholderText("")
            self.notice.setText(self._reason(error))
        elif not isinstance(result, bytes):
            self.picture.show_picture(result, name)
            self.contents.setCurrentWidget(self.picture)
        elif b"\0" not in result and len(result) <= _PREVIEW_BYTES:
            self._show_text(result)  # Text with the name of a picture.
        else:
            self.body.setPlaceholderText(ui_extra("This image can't be shown here. Export a copy to open it.") if suffix(name) in SUFFIXES
                                         else ui_extra("This file is not text. Export a copy to open it."))

    def _show_text(self, data):
        self.body.setPlaceholderText(ui_extra("This file is empty."))
        text = data.decode("utf-8", errors="replace")
        self.body.setPlainText(text[:_PREVIEW_CHARS])
        if len(text) > _PREVIEW_CHARS:
            self.notice.setText(ui_extra("The preview shows only the beginning of this file."))

    def copy_files(self):
        self._plan_copy(QFileDialog.getOpenFileNames(self, ui_extra("Copy files into your private area"), str(Path.home()))[0])

    def copy_folder(self):
        folder = QFileDialog.getExistingDirectory(self, ui_extra("Copy a folder into your private area"), str(Path.home()))
        self._plan_copy([folder] if folder else [])

    def _allowed(self, path):
        if any(path.is_relative_to(root) for root in self._files.session.protected_roots):
            raise PrivateFileError("The files of your profile can't be copied into it.", path.name)

    def _plan_copy(self, sources):
        if not sources or self._work is not None:
            return
        self.notice.setText(ui_extra("Checking the files…"))

        def planned(plan, error):
            if error is not None:
                self.notice.setText(self._reason(error))
            elif not plan:
                self.notice.setText(ui_extra("There are no files in this folder."))
            elif not self._closing:
                self._copy(plan)
        self._start(lambda token, report: self._files.plan_copy(sources, allowed=self._allowed), planned)

    def _copy(self, plan):
        def copied(saved, error):
            saved = error.saved if isinstance(error, CopyStopped) else saved or []
            texts = [str(ui_extra("Copied in: {count} of {total}. The originals are still in their folder and are not encrypted.",
                                  count=len(saved), total=len(plan)))]
            if error is not None:
                cause = error.__cause__ if isinstance(error, CopyStopped) else error
                texts.append(self._reason(cause) if isinstance(cause, (PrivateFileError, VaultError, OSError))
                             else str(ui_extra("A file could not be read.")))
            self.notice.setText(" ".join(texts))
        self.notice.setText(ui_extra("Encrypting…"))
        self._start(lambda token, report: self._files.copy_in(plan, token=token, report=report), copied,
                    total=sum(size for _, _, size in plan))

    def export(self):
        names = self._selected()
        folder = QFileDialog.getExistingDirectory(self, ui_extra("Export unprotected copies to"))
        if not names or not folder:
            return

        def exported(count, error):
            if isinstance(error, TaskCancelled):
                self.notice.setText(ui_extra("Stopped. Copies that were complete are still there and are not encrypted."))
            elif error is not None:
                self.notice.setText(self._reason(error))
            else:
                self.notice.setText(ui_extra("Exported: {count}. These copies are not encrypted and stay there after locking.", count=count))
        self.notice.setText(ui_extra("Exporting…"))
        self._start(lambda token, report: self._files.export(names, folder, token=token, report=report), exported,
                    total=sum(self._files.size(name) for name in names))

    def delete(self):
        names = self._selected()
        if not names or not confirm(self, ui_extra("Delete private files?"), ui_extra(
                "Delete the selected files for good? There is no Recycle Bin. Chats and profile backups can still contain their text.")):
            return

        def remove():
            for name in names:
                self._files.delete(name, expected=self._files.find(name)[1])
            self.notice.setText(ui_extra("Deleted."))
        self._attempt(remove)
        self._attempt(self.reload)

    def toggle_hidden(self):
        def change():
            self._files.hide(not self._files.hidden)
            self.reload()
            self.notice.setText(ui_extra("Hidden. Open it again with your password in Settings > Personal profile > Security.")
                                if self._files.hidden else ui_extra("The private area is shown in General settings again."))
        self._attempt(change)

    def _locked(self):
        self._work = None  # Drained before this.
        self._clear()
        self.reject()

    def _clear(self):
        self._release()
        looking, self._looking, self._wanted = self._looking, None, None
        if looking is not None:
            looking.wait()
            looking.result = None
        self.picture.clear()
        self.body.clear()
        self._empty_list()
