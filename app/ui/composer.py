"""Shared chat composer paint, controls and typography."""
from app.ui.localization import ui_text, QFrame, QLabel, QPushButton, QTextEdit, QWidget

from collections import deque
from itertools import repeat
import re
from pathlib import Path

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QIcon, QLinearGradient, QPainter, QPainterPath,
                           QPalette, QPen, QPolygonF, QTextCursor, QTextLayout)
from PySide6.QtWidgets import QGraphicsOpacityEffect, QHBoxLayout, QSizePolicy, QStyle, QStyledItemDelegate
from app.ui.inputs import ScrollSafeComboBox
from app.ui.motion import OpeningFade
from app.ui.motion_runtime import MotionVariantAnimation, motion_policy
from app.ui.status import ThinkingDots
from app.ui.theme_runtime import apply_theme_style, set_theme_icon, theme_color

ASSETS = Path(__file__).with_name("assets")
COMPOSER_WIDTH = 799
COMPOSER_HEIGHT = 54
MESSAGE_COMPOSER_HEIGHT = 110
INPUT_HEIGHT = 41
COMPOSER_CONTROL_SIZE = 34

REASONING_LABELS = {"none": "None", "minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra High", "max": "Max"}


def composer_selector(parent, name, width):
    selector = ComposerModelSelector(parent)
    selector.setObjectName("composerSelector")
    selector.setAccessibleName(name)
    selector.setFixedSize(width, COMPOSER_CONTROL_SIZE)
    return selector


class ComposerModelSelector(ScrollSafeComboBox):
    """Keep the composer's model list above its trigger and within the screen."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._placing_popup = False
        self._model_popup = None
        self.picker = None  # Takes the place of the plain list when there are providers to choose from.

    def showPopup(self):  # noqa: N802
        if self.picker is not None:
            if self.picker.isVisible():
                self.picker.hide()
            else:
                self.picker.reveal()
            return
        popup = self.view().window()
        if self.mapToGlobal(QPoint()).y() <= self.screen().availableGeometry().top() + 6:
            return
        if popup is not self._model_popup:
            self._model_popup = popup
            popup.setObjectName("composerModelPopup")
            view = self.view()
            view.setObjectName("composerModelList")
            view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.setItemDelegate(_ComposerModelDelegate(self))
            apply_theme_style(popup, MODEL_POPUP_STYLE)
            self.opening = OpeningFade(popup)
        popup.installEventFilter(self)
        super().showPopup()

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is getattr(self, "_model_popup", None) and not self._placing_popup:
            if event.type() == QEvent.Type.Show or (
                watched.isVisible() and event.type() in (QEvent.Type.Move, QEvent.Type.Resize)
            ):
                self._position_popup(watched)
        return super().eventFilter(watched, event)

    def _position_popup(self, popup):
        bounds = self.screen().availableGeometry()
        anchor = self.mapToGlobal(QPoint(0, 0))
        height = min(popup.height(), anchor.y() - bounds.top() - 6)
        if height <= 0:
            return
        width = min(bounds.width(), max(popup.width(), self.view().minimumWidth()))
        x = max(bounds.left(), min(anchor.x() + self.width() - width, bounds.right() - width + 1))
        self._placing_popup = True
        try:
            popup.setGeometry(QRect(x, anchor.y() - height - 6, width, height))
        finally:
            self._placing_popup = False


class _ComposerModelDelegate(QStyledItemDelegate):
    def __init__(self, selector):
        super().__init__(selector.view())
        self.selector = selector

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.row() != self.selector.currentIndex():
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = (theme_color(self.selector, "#f4f6fb", "selection_text")
               if option.state & QStyle.StateFlag.State_Selected else theme_color(self.selector, "#74b6ff", "accent"))
        painter.setPen(QPen(ink, 1.6,
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        x, y = option.rect.right() - 15, option.rect.center().y()
        painter.drawPolyline(QPolygonF([QPointF(x - 4, y), QPointF(x - 1, y + 3), QPointF(x + 4, y - 3)]))
        painter.restore()


MODEL_POPUP_STYLE = """
QFrame#composerModelPopup {
    background: #262a33; border: 1px solid #4b505d; border-radius: 10px;
}
QListView#composerModelList {
    background: transparent; color: #dedee0; border: none; outline: none; padding: 5px;
    font-family: Saira; font-size: 13px;
}
QListView#composerModelList::item {
    min-height: 32px; padding: 0 28px 0 10px; border-radius: 6px;
}
QListView#composerModelList::item:hover { background: #3e4551; }
QListView#composerModelList::item:selected { background: #414753; color: #f4f6fb; }
QListView#composerModelList QScrollBar:vertical { width: 6px; margin: 5px 0; }
QListView#composerModelList QScrollBar::handle:vertical {
    background: #3f4149; border-radius: 3px; min-height: 36px; margin: 0;
}
"""


def composer_microphone(parent):
    button = QPushButton(parent)
    button.setObjectName("composerMicrophone")
    button.setFixedSize(COMPOSER_CONTROL_SIZE, COMPOSER_CONTROL_SIZE)
    configure_microphone(button)
    button.setEnabled(False)
    return button


def configure_microphone(button):
    set_theme_icon(button, "microphone")
    button.setIconSize(QSize(22, 22))
    button.setAccessibleName("Enter voice mode")
    button.setToolTip("Enter voice mode")


def configure_stop(button, label):
    set_theme_icon(button, "stop")
    button.setIconSize(QSize(14, 14))
    button.setAccessibleName(label)
    button.setToolTip(label)


class MessageInput(QTextEdit):
    submit_requested = Signal()
    attachments_requested = Signal(object)
    cancelled_ptt_key = None

    def canInsertFromMimeData(self, source):  # noqa: N802
        return source.hasImage() or (source.hasUrls() and all(u.isLocalFile() for u in source.urls())) or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):  # noqa: N802
        if source.hasImage() or (source.hasUrls() and all(u.isLocalFile() for u in source.urls())):
            self.attachments_requested.emit(source)
        else:
            super().insertFromMimeData(source)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == self.cancelled_ptt_key:
            if event.isAutoRepeat():
                event.accept()
                return
            self.cancelled_ptt_key = None
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.submit_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):  # noqa: N802
        if event.key() == self.cancelled_ptt_key and not event.isAutoRepeat():
            self.cancelled_ptt_key = None
        super().keyReleaseEvent(event)


_BULLET = re.compile(r"[ \t]*- ")


class DictationWaveform:
    """Fixed samples painted in the editor viewport, without another layout."""

    spacing = 5

    def __init__(self, editor):
        self.editor = editor
        self.timer = QTimer(editor)
        self.timer.timeout.connect(self.advance)
        self.reveal = MotionVariantAnimation(editor)
        self.reveal.setDuration(280)
        self.reveal.setStartValue(0.0)
        self.reveal.setEndValue(1.0)
        self.reveal.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self.reveal.valueChanged.connect(lambda _: editor.viewport().update())
        self.thinking = ThinkingDots(editor.viewport())
        self.thinking.setAccessibleName(ui_text("Transcribing…"))
        self.samples = None
        self.peak = 0.0

    def _capacity(self):
        return max(1, self.editor.viewport().width() // self.spacing)

    def start(self):
        count = self._capacity()
        self.samples = deque([0.0] * count, maxlen=count)
        self.peak = 0.0
        self.timer.start(self._interval())
        self.reveal.start()
        self.editor.viewport().update()

    def _interval(self):
        policy = motion_policy(self.editor)
        # Reduced motion retains essential input feedback at a slower cadence.
        return 150 if policy.reduced_motion else max(16, policy.duration(50))

    def accept_level(self, level):
        if self.timer.isActive():
            self.peak = max(self.peak, level)

    def advance(self):
        if self.samples is None:
            return
        count = self._capacity()
        if count != self.samples.maxlen:
            history = deque([0.0] * count, maxlen=count)
            history.extend(self.samples)
            self.samples = history
        self.samples.append(self.peak)
        self.peak = 0.0
        interval = self._interval()
        if interval != self.timer.interval():
            self.timer.setInterval(interval)
        self.editor.viewport().update()

    def freeze(self):
        self.timer.stop()
        self.reveal.stop()
        viewport = self.editor.viewport()
        self.thinking.move(0, (viewport.height() - self.thinking.height()) // 2)
        self.thinking.start()
        # A fast reply can otherwise clear a queued update before its first
        # paint. Draw just the editor before the native microphone drains.
        viewport.repaint()

    def clear(self):
        self.timer.stop()
        self.reveal.stop()
        self.thinking.stop()
        self.samples = None
        self.peak = 0.0
        self.editor.viewport().update()

    def paint(self):
        if not self.thinking.isHidden():
            return
        viewport = self.editor.viewport()
        painter = QPainter(viewport)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = self.editor.palette().text().color()
        ink.setAlphaF(0.58)
        painter.setPen(QPen(ink, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        y = viewport.height() / 2
        x = viewport.width() - self.spacing / 2
        # Reveal dots from the right while the first real samples accumulate.
        levels = reversed(self.samples)
        if self.reveal.state() != self.reveal.State.Stopped:
            levels = repeat(0.0, round(len(self.samples) * self.reveal.currentValue()))
        for level in levels:
            if level:
                extent = level * min(12, y - 1)
                painter.drawLine(QPointF(x, y - extent), QPointF(x, y + extent))
            else:
                painter.drawPoint(QPointF(x, y))
            x -= self.spacing
        painter.end()


class ChatInput(MessageInput):
    """Keep Markdown as the editable document, including the list markers."""

    def __init__(self):
        super().__init__()
        self.waveform = DictationWaveform(self)
        self._held_suggestion = None  # Kept while a draft hides it.
        self._suggestion = None  # The one on screen.
        self._composing = False
        self._pending_follow_up = None
        self.idle_placeholder = ui_text("Ask O.R.S.I.")
        # Swap the preview before Qt lays out an edit. Tab then replaces it in
        # a single layout pass without briefly sizing an empty composer.
        self.document().contentsChange.connect(self._sync_suggestion)
        self.document().contentsChange.connect(self._indent_bullets)

    def begin_follow_up(self, job):
        self.dismiss_suggestion()
        if not self.document().isEmpty() or self.isReadOnly():
            return False
        self._pending_follow_up = job
        return True

    def finish_follow_up(self, job, prompt):
        if self._pending_follow_up is job:
            self._pending_follow_up = None
            self.suggest_follow_up(prompt)

    def suggest_follow_up(self, prompt):
        if self._pending_follow_up is not None:
            self._pending_follow_up.cancel()
            self._pending_follow_up = None
        self._held_suggestion = prompt or None
        self._sync_suggestion()

    def _sync_suggestion(self):
        """Show the held suggestion only while there is no draft."""
        document = self.document()
        visible = document.isEmpty() and not self._composing and not self.isReadOnly()
        prompt = self._held_suggestion if visible else None
        preedit = document.firstBlock().layout().preeditAreaText()
        if prompt == self._suggestion and (not prompt or preedit == prompt):
            return
        if not self._suggestion and preedit:
            return  # Never take over an active input method composition.
        self._suggestion = prompt
        self.setPlaceholderText(prompt or self.idle_placeholder)
        self._layout_suggestion()
        if prompt:
            self.verticalScrollBar().setValue(0)

    def _layout_suggestion(self):
        # Qt lays out preedit text with the actual block font, viewport width
        # and scrollbar, without adding anything to the draft or undo stack.
        layout = self.document().firstBlock().layout()
        prompt = self._suggestion
        layout.setPreeditArea(0 if prompt else -1, prompt or "")
        if prompt:
            span = QTextLayout.FormatRange()
            span.start = 0
            span.length = len(prompt.encode("utf-16-le")) // 2  # Qt cursor units
            span.format.setForeground(self.palette().brush(QPalette.ColorRole.PlaceholderText))
            layout.setFormats([span])
        else:
            layout.clearFormats()
        self.document().markContentsDirty(0, 1)
        self.viewport().update()  # The key hint sits outside the text layout.

    def changeEvent(self, event):  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and getattr(self, "_suggestion", None):
            self._layout_suggestion()

    def inputMethodEvent(self, event):  # noqa: N802
        self._composing = bool(event.preeditString() or event.commitString())
        self._sync_suggestion()
        super().inputMethodEvent(event)
        self._composing = bool(event.preeditString())
        self._sync_suggestion()

    def dismiss_suggestion(self):
        if self._held_suggestion or self._pending_follow_up:
            self.suggest_follow_up(None)

    def clear(self):
        """Empty the composer for good. Deleting a draft by hand restores the suggestion."""
        self.dismiss_suggestion()
        super().clear()

    # Qt would commit the preview as an unfinished composition on a double
    # click or a slight drag. There is no draft to select, so focus is enough.
    def mousePressEvent(self, event):  # noqa: N802
        if not self._suggestion:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802
        if not self._suggestion:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if not self._suggestion:
            super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        if not self._suggestion:
            super().mouseDoubleClickEvent(event)

    def _indent_bullets(self, position, removed, added):
        # Restrict work to the blocks touched by this edit, including pasted
        # paragraphs. Join layout changes to the text edit for undo/redo.
        document = self.document()
        # Undo restores saved block formats. Never replace the redo stack.
        if self.isReadOnly() or document.isRedoAvailable():
            return
        block = document.findBlock(position)
        metrics = QFontMetricsF(self.font())
        edit = None
        while block.isValid() and block.position() <= position + added:
            match = _BULLET.match(block.text())
            fmt = block.blockFormat()
            indent = metrics.horizontalAdvance(match[0]) if match else 0
            if fmt.leftMargin() != indent:
                if edit is None:
                    edit = QTextCursor(block)
                    edit.joinPreviousEditBlock()
                fmt.setLeftMargin(indent)
                fmt.setTextIndent(-indent)
                QTextCursor(block).setBlockFormat(fmt)
            block = block.next()
        if edit is not None:
            edit.endEditBlock()

    def paintEvent(self, event):  # noqa: N802
        if self.waveform.samples is not None:
            self.waveform.paint()
            return
        super().paintEvent(event)
        if self.isReadOnly():
            return
        if self._suggestion:
            self._paint_tab_hint()
        # Cover the original dash with a round marker. The underlying text,
        # cursor offsets, selection and clipboard remain ordinary Markdown.
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.palette().text())
        block = self.cursorForPosition(event.rect().topLeft()).block()
        while block.isValid():
            cursor = QTextCursor(block)
            if self.cursorRect(cursor).top() > event.rect().bottom():
                break
            match = _BULLET.match(block.text())
            if match:
                cursor.setPosition(block.position() + match.end() - 2)
                rect = self.cursorRect(cursor)
                width = self.fontMetrics().horizontalAdvance("-")
                radius = max(2.5, width / 2)
                painter.drawEllipse(QPointF(rect.x() + width / 2, rect.center().y() + 1), radius, radius)
            block = block.next()
        painter.end()

    def _tab_hint_rect(self):
        """Place the key after the last line, or nowhere when it would not fit."""
        layout = self.document().firstBlock().layout()
        if not layout.lineCount():
            return None
        line = layout.lineAt(layout.lineCount() - 1)
        text = line.naturalTextRect().translated(layout.position())
        font = QFont(self.font())
        font.setPointSizeF(max(7.0, self.fontInfo().pointSizeF() * 0.75))
        metrics = QFontMetricsF(font)
        width, height = metrics.horizontalAdvance("Tab") + 10, metrics.height() + 2
        rect = QRectF(text.right() + 8, text.center().y() - height / 2 - self.verticalScrollBar().value(),
                      width, height)
        return (rect, font) if rect.right() <= self.viewport().width() - 2 else None

    def _paint_tab_hint(self):
        hint = self._tab_hint_rect()
        if hint is None:
            return
        rect, font = hint
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(self.palette().placeholderText().color(), 1))
        painter.drawRoundedRect(rect, 4, 4)
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "Tab")
        painter.end()

    def insertPlainText(self, text):  # noqa: N802
        cursor = self.textCursor()
        cursor.beginEditBlock()
        super().insertPlainText(text)
        cursor.endEditBlock()

    def keyPressEvent(self, event):  # noqa: N802
        if self.isReadOnly() or event.key() == self.cancelled_ptt_key:
            return super().keyPressEvent(event)
        key, modifiers = event.key(), event.modifiers()
        modifiers &= ~Qt.KeyboardModifier.KeypadModifier
        plain = modifiers == Qt.KeyboardModifier.NoModifier
        if (plain and key == Qt.Key.Key_Escape and self.document().isEmpty()
                and (self._suggestion or self._pending_follow_up)):
            self.dismiss_suggestion()
            return
        if plain and key == Qt.Key.Key_Tab and self._suggestion and self.document().isEmpty():
            self.insertPlainText(self._suggestion)
            self.ensureCursorVisible()
            return

        cursor = self.textCursor()
        line = cursor.block().text()
        marker = _BULLET.match(line)
        enter = key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        newline = enter and modifiers == Qt.KeyboardModifier.ShiftModifier
        if marker and (newline or plain and (enter or key == Qt.Key.Key_Backspace)):
            empty = not line[marker.end():].strip()
            remove = key == Qt.Key.Key_Backspace and cursor.positionInBlock() == marker.end()
            if not cursor.hasSelection() and (enter and empty or remove):
                cursor.beginEditBlock()
                cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
                cursor.setPosition(cursor.position() + (len(line) if empty else marker.end()),
                                   QTextCursor.MoveMode.KeepAnchor)
                cursor.removeSelectedText()
                cursor.endEditBlock()
                self.setTextCursor(cursor)
                return
            if enter:
                if not cursor.hasSelection() and cursor.positionInBlock() < marker.end():
                    cursor.setPosition(cursor.block().position() + marker.end())
                    self.setTextCursor(cursor)
                self.insertPlainText("\n" + marker[0])
                return
        if newline:
            # Use a paragraph boundary so the next line can start its own list.
            self.insertPlainText("\n")
            return
        # Qt normally coalesces typing. Isolate edits to the marker itself so
        # a single undo restores both the prefix and its hanging indent.
        offset = cursor.positionInBlock()
        prefix = line.lstrip(" \t")
        whitespace = len(line) - len(prefix)
        near_dash = offset <= whitespace + 2 and "-" in prefix[:2]
        inserting_dash = event.text() == "-" and offset < whitespace
        if plain and not enter and (inserting_dash or near_dash and (not marker or offset < marker.end())):
            cursor.beginEditBlock()
            super().keyPressEvent(event)
            cursor.endEditBlock()
            return
        super().keyPressEvent(event)


class ComposerFrame(QFrame):
    """Paint the same pill in chat and image inspection."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAutoFillBackground(False)
        self._panel_visible = True

    def set_panel_visible(self, visible):
        if self._panel_visible != visible:
            self._panel_visible = visible
            self.update()

    def paintEvent(self, event):  # noqa: N802
        if not self._panel_visible:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1., 1., -1., -1.)
        radius = min(27., rect.height() / 2)
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        fill.setColorAt(0., theme_color(self, "#2c3036", "composer_top"))
        fill.setColorAt(.45, theme_color(self, "#2a2e34", "composer_middle"))
        fill.setColorAt(1., theme_color(self, "#282c32", "composer_bottom"))
        painter.setPen(theme_color(self, "#373c43", "composer_border"))
        painter.setBrush(fill)
        painter.drawPath(path)
        painter.setPen(theme_color(self, QColor(255, 255, 255, 8), "composer_highlight"))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(2., 2., -2., -2.), max(1., radius - 2), max(1., radius - 2))


class VoiceExitButton(QPushButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("voiceExitButton")
        self.setFixedSize(COMPOSER_CONTROL_SIZE, COMPOSER_CONTROL_SIZE)
        self.setToolTip(ui_text("Leave voice mode"))
        self.setAccessibleName(ui_text("Leave voice mode"))

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(theme_color(self, "#dedee0", "composer_text"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        center = QRectF(self.rect()).center()
        for x in (-4.5, 4.5):
            diagonal = QPointF(x, 4.5)
            painter.drawLine(center - diagonal, center + diagonal)


class VoiceModelButton(QPushButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("voiceModelButton")
        self.setFixedSize(COMPOSER_CONTROL_SIZE, COMPOSER_CONTROL_SIZE)
        self.setToolTip(ui_text("Model settings"))
        self.setAccessibleName(ui_text("Model settings"))

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = (theme_color(self, "#cbd0da", "icon") if self.isEnabled()
               else theme_color(self, "#777d8b", "text_disabled"))
        pen = QPen(ink, 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        center = QRectF(self.rect()).center()
        for x in (-4, 0, 4):
            painter.drawLine(center + QPointF(x, -5), center + QPointF(x, 5))


class VoiceModelPanel(QFrame):
    """An in-window popover so the existing selectors can open their own menus."""

    def __init__(self, parent, anchor, voice_row):
        super().__init__(parent)
        self.setObjectName("voiceModelPanel")
        self._anchor = anchor
        self._voice_row = voice_row
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        self._opacity = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._opacity)
        self.animation = MotionVariantAnimation(self)
        self.animation.setDuration(200)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._place)
        self.animation.finished.connect(lambda: self._place(1.0))
        self.hide()

    def reveal(self):
        self._place(0.0)
        self.show()
        self.raise_()
        self.animation.start()

    def reposition(self):
        if self.isVisible():
            running = self.animation.state() == MotionVariantAnimation.State.Running
            self._place(self.animation.currentValue() if running else 1.0)

    def _place(self, progress):
        self.resize(self.sizeHint())
        parent = self.parentWidget()
        anchor_x = self._anchor.mapTo(parent, QPoint()).x()
        x = max(8, min(anchor_x, parent.width() - self.width() - 8))
        row_top = self._voice_row.mapTo(parent, QPoint()).y()
        y = row_top - self.height() - 8 + round(12 * (1 - progress))
        self.move(x, max(8, y))
        self._opacity.setOpacity(progress)
        self._opacity.setEnabled(progress < 1.0)

    def hideEvent(self, event):  # noqa: N802
        self.animation.stop()
        super().hideEvent(event)


def composer_tools(parent):
    tools = QWidget(parent)
    tools.setObjectName("composerTools")
    tools.setFixedHeight(COMPOSER_CONTROL_SIZE)
    layout = QHBoxLayout(tools)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    buttons = []
    for name, asset, description in (
        ("composerAddPlaceholder", "plus.svg", "Attach images or files"),
        ("composerFolderPlaceholder", "folder.svg", "Folder (placeholder)"),
    ):
        button = QPushButton(tools)
        button.setObjectName(name)
        button.setFixedSize(COMPOSER_CONTROL_SIZE, COMPOSER_CONTROL_SIZE)
        set_theme_icon(button, "attach" if asset == "plus.svg" else "folder")
        button.setIconSize(QSize(24, 24))
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setToolTip(ui_text(description))
        button.setAccessibleName(ui_text(description))
        button.setAutoDefault(False)
        layout.addWidget(button)
        buttons.append(button)
    return tools, *buttons


class ComposerDirectory(QFrame):
    """A quiet, elided folder label with the full path available on hover."""

    clear_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("composerDirectory")
        self.setFixedHeight(26)
        self.setMaximumWidth(220)
        self._name = ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 4, 0)
        layout.setSpacing(6)
        self.label = QLabel(self)
        self.label.setObjectName("composerDirectoryName")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.clear_button = QPushButton("\u00d7", self)
        self.clear_button.setObjectName("composerDirectoryClear")
        self.clear_button.setFixedSize(20, 20)
        self.clear_button.setToolTip(ui_text('Clear working folder'))
        self.clear_button.setAccessibleName(ui_text('Clear working folder'))
        self.clear_button.clicked.connect(self.clear_requested)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.clear_button)
        self.label.installEventFilter(self)

    def set_directory(self, directory):
        self._name = (directory.name or str(directory)) if directory is not None else ""
        path = str(directory) if directory is not None else ""
        self.setToolTip(path)
        self.label.setToolTip(path)
        self.label.setAccessibleName(path)
        self._fit_name()

    def _fit_name(self):
        self.setMaximumWidth(min(220, self.label.fontMetrics().horizontalAdvance(self._name) + 42))
        self._elide_name()

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self.label:
            if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
                self._fit_name()
            elif event.type() == QEvent.Type.Resize:
                self._elide_name()
        return super().eventFilter(watched, event)

    def _elide_name(self):
        self.label.setText(self.label.fontMetrics().elidedText(
            self._name, Qt.TextElideMode.ElideMiddle, max(0, self.label.width())))

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._elide_name()


def configure_input(input):
    input.setObjectName("messageInput")
    input.setPlaceholderText(ui_text('Ask O.R.S.I.'))
    input.setAcceptRichText(False)
    input.setFixedHeight(INPUT_HEIGHT)
    input.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    palette = input.palette()
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#a2a8ba"))
    input.setPalette(palette)


def configure_send(button):
    button.setObjectName("sendButton")
    button.setFixedSize(COMPOSER_CONTROL_SIZE, COMPOSER_CONTROL_SIZE)
    set_theme_icon(button, "send")
    button.setIconSize(QSize(28, 28))
    button.setToolTip(ui_text('Send'))
    button.setAccessibleName(ui_text('Send'))
    button.setAutoDefault(False)


COMPOSER_STYLE = """
QFrame#composer { background: transparent; border: none; border-radius: 27px; }
QWidget#composerTools { background: transparent; border: none; }
QFrame#composerDirectory {
    background: rgba(255, 255, 255, 8); border: 1px solid #373c43; border-radius: 13px;
}
QLabel#composerDirectoryName {
    background: transparent; color: #a2a8ba; border: none; font-family: Saira; font-size: 12px;
}
QPushButton#composerDirectoryClear {
    background: transparent; color: #a2a8ba; border: none; border-radius: 10px;
    padding: 0; font-size: 15px;
}
QPushButton#composerDirectoryClear:hover, QPushButton#composerDirectoryClear:focus {
    background: rgba(255, 255, 255, 14); color: #dedee0;
}
QPushButton#reasoningSelector {
    background: transparent; color: #dedee0; border: none; border-radius: 17px;
    padding: 3px 22px 3px 8px; font-family: Saira; font-size: 13px;
}
QPushButton#reasoningSelector:hover, QPushButton#reasoningSelector:focus { background: rgba(255, 255, 255, 14); }
QPushButton#reasoningSelector:disabled { color: #777d8b; }
QComboBox#composerSelector {
    background: transparent; color: #dedee0; border: none; border-radius: 17px; combobox-popup: 0;
    padding: 3px 8px; font-family: Saira; font-size: 13px;
}
QComboBox#composerSelector:hover, QComboBox#composerSelector:focus { background: rgba(255, 255, 255, 14); }
QComboBox#composerSelector:disabled { color: #777d8b; }
QComboBox#composerSelector::drop-down { border: none; width: 18px; }
QPushButton#composerAddPlaceholder, QPushButton#composerFolderPlaceholder, QPushButton#composerMicrophone,
QPushButton#sendButton, QPushButton#stopButton, QPushButton#voiceExitButton, QPushButton#voiceModelButton {
    background: transparent; border: none; border-radius: 17px; padding: 0;
}
QLabel#voiceHint { color: #a2a8ba; font-family: Saira; font-size: 16px; }
QLabel#liveCaption { color: #dedee0; font-family: Saira; font-size: 16px; }
QLabel#liveCaption[listening="true"] { color: #a2a8ba; font-size: 13px; }
QToolButton#liveVoiceOptions {
    background: rgba(255, 255, 255, 8); color: #dce2ee; border: 1px solid #373c43;
    border-radius: 12px; padding: 4px 28px 4px 12px; font-family: Saira; font-size: 13px;
}
QToolButton#liveVoiceOptions:hover, QToolButton#liveVoiceOptions:focus { background: rgba(255, 255, 255, 14); }
QToolButton#liveVoiceOptions:pressed { background: rgba(255, 255, 255, 22); }
QPushButton#composerAddPlaceholder:hover, QPushButton#composerFolderPlaceholder:hover, QPushButton#composerMicrophone:hover,
QPushButton#sendButton:hover, QPushButton#stopButton:hover,
QPushButton#voiceExitButton:hover, QPushButton#voiceExitButton:focus,
QPushButton#voiceModelButton:hover, QPushButton#voiceModelButton:focus { background: rgba(255, 255, 255, 14); }
QPushButton#composerAddPlaceholder:pressed, QPushButton#composerFolderPlaceholder:pressed, QPushButton#composerMicrophone:pressed,
QPushButton#sendButton:pressed, QPushButton#stopButton:pressed,
QPushButton#voiceExitButton:pressed, QPushButton#voiceModelButton:pressed { background: rgba(255, 255, 255, 8); }
QPushButton#composerAddPlaceholder:disabled, QPushButton#composerFolderPlaceholder:disabled, QPushButton#composerMicrophone:disabled,
QPushButton#sendButton:disabled, QPushButton#stopButton:disabled, QPushButton#voiceModelButton:disabled { background: transparent; }
QFrame#voiceModelPanel { background: #202328; border: 1px solid #35393f; border-radius: 14px; }
QTextEdit#messageInput {
    color: #dedee0; background: transparent; border: none; padding: 4px 0 3px 4px;
    font-family: Saira; font-size: 17px; font-weight: 400; selection-background-color: #666666;
}
QTextEdit#messageInput:focus { border: none; }
QTextEdit#messageInput:disabled { color: #777777; background: transparent; }
"""
COMPOSER_STYLE += f'''QComboBox#composerSelector::down-arrow {{
    image: url("{(ASSETS / 'chevron-up.svg').as_posix()}"); width: 10px; height: 6px;
}}
QToolButton#liveVoiceOptions::menu-indicator {{
    image: url("{(ASSETS / 'chevron-down.svg').as_posix()}"); width: 10px; height: 6px;
    subcontrol-origin: padding; subcontrol-position: right center; right: 10px;
}}'''
