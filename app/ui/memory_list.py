"""What O.R.S.I. remembers about the user, where it was said, and ways to add, correct and forget it."""
from datetime import datetime
import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout,
                               QWidget)

from app.memory.saved import MAX_SAVED_CHARS
from app.ui.localization import ui_extra
from app.ui.personal_profile import confirm
from app.ui.settings_style import DEPLOYMENT_DIALOG_GRADIENT
from app.ui.theme_runtime import apply_theme_style

log = logging.getLogger(__name__)

_KINDS = {"about": "About you", "preference": "Preference", "decision": "Decision"}
_SHOWN = 200
_STYLE = f"QDialog#memoryDialog {{background:{DEPLOYMENT_DIALOG_GRADIENT};}}" + """
QDialog QScrollArea, QWidget#memoryViewport, QWidget#memoryRows {background:transparent; border:none;}
QLabel {color:#dce2ee; background:transparent; font-size:14px;}
QLabel#memoryTitle {font-size:20px; font-weight:500;}
QLabel#memoryDetail {color:#a6aebe; font-size:12px;}
QFrame#memorySummary {background:#292d36; border:none; border-radius:6px;}
QFrame#memoryRow {background:transparent; border:none; border-bottom:1px solid #3a4050;}
QLineEdit {color:#eeeeef; background:#292d36; border:1px solid #4b505d; border-radius:6px; padding:7px;}
QLineEdit:focus {border:1px solid #91bfe0;}
QPushButton {color:#dce2ee; background:#243247; border:1px solid #40536d; border-radius:6px; padding:6px 14px;}
QPushButton:hover {background:#2d4059;}
QPushButton:focus {border:1px solid #91bfe0;}
QPushButton#memorySource {background:transparent; border:none; padding:0; color:#91bfe0; font-size:12px; text-align:left;}
QPushButton#memorySource:hover, QPushButton#memorySource:focus {text-decoration:underline;}
"""


def _day(said):
    try:
        moment = datetime.fromisoformat(said)
        return (moment.astimezone() if moment.tzinfo else moment).strftime("%Y-%m-%d")
    except ValueError:
        return said[:10]


class MemoryList(QDialog):
    chat_requested = Signal(str)

    def __init__(self, parent, memory, title_of):
        """title_of returns the shown name of a chat, or None if it can't be opened."""
        super().__init__(parent)
        self._memory, self._title_of = memory, title_of
        self._editing = None
        self.setObjectName("memoryDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setWindowTitle(ui_extra("What O.R.S.I. remembers"))
        self.resize(720, 680)
        self.setMinimumSize(440, 360)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        heading = QLabel(ui_extra("What O.R.S.I. remembers"))
        heading.setObjectName("memoryTitle")
        layout.addWidget(heading)
        self.summary = QFrame()
        self.summary.setObjectName("memorySummary")
        box = QVBoxLayout(self.summary)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(6)
        self.summary_text = QLabel()
        self.summary_text.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_text.setWordWrap(True)
        self.summary_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(self.summary_text)
        self.summary_detail = QLabel()
        self.summary_detail.setObjectName("memoryDetail")
        self.summary_detail.setWordWrap(True)
        box.addWidget(self.summary_detail)
        layout.addWidget(self.summary)
        adding = QHBoxLayout()
        self.new_text = QLineEdit()
        self.new_text.setMaxLength(MAX_SAVED_CHARS)
        self.new_text.setPlaceholderText(ui_extra("Add something she should remember..."))
        self.new_text.setAccessibleName(ui_extra("Something to remember"))
        self.new_text.returnPressed.connect(self.add)
        adding.addWidget(self.new_text, 1)
        self.add_button = QPushButton(ui_extra("Add"))
        self.add_button.setAutoDefault(False)
        self.add_button.clicked.connect(self.add)
        adding.addWidget(self.add_button)
        layout.addLayout(adding)
        self.search = QLineEdit()
        self.search.setPlaceholderText(ui_extra("Search..."))
        self.search.setAccessibleName(ui_extra("Search what is remembered"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.show_facts)
        layout.addWidget(self.search)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.viewport().setObjectName("memoryViewport")
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.area, 1)
        bottom = QHBoxLayout()
        self.forget_all = QPushButton(ui_extra("Forget everything"))
        self.forget_all.setAutoDefault(False)
        self.forget_all.clicked.connect(self.forget_everything)
        bottom.addWidget(self.forget_all)
        self.notice = QLabel()
        self.notice.setObjectName("memoryDetail")
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        bottom.addWidget(self.notice, 1)
        close = QPushButton(ui_extra("Close"))
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        layout.addLayout(bottom)
        apply_theme_style(self, _STYLE)
        self.reload()

    def reload(self):
        self._editing = None
        self.facts = self._memory.facts()
        summary = self._memory.summary()
        self.summary.setVisible(summary is not None)
        if summary is not None:
            self.summary_text.setText(summary[1])
            self.summary_detail.setText(ui_extra("In short, as of {day}. Used in every chat and rewritten when the list "
                                                 "below changes.", day=summary[0]))
        self.show_facts()

    def show_facts(self):
        wanted = self.search.text().strip().casefold()
        found = [fact for fact in self.facts if wanted in fact["text"].casefold()]
        rows = QWidget()
        rows.setObjectName("memoryRows")
        box = QVBoxLayout(rows)
        box.setContentsMargins(0, 0, 8, 0)
        box.setSpacing(0)
        for fact in found[:_SHOWN]:
            box.addWidget(self._row(fact))
        if not found:
            empty = QLabel(ui_extra("Nothing found.") if self.facts else ui_extra(
                "Nothing yet. With an OpenAI Cloud model, O.R.S.I. notes lasting facts, preferences and decisions "
                "from your messages shortly after you stop writing. You can also ask her to remember something."))
            empty.setObjectName("memoryEmpty")
            empty.setWordWrap(True)
            box.addWidget(empty)
        box.addStretch()
        self.area.setWidget(rows)
        self.notice.setText(ui_extra("Showing {shown} of {total}. Search to find the others.", shown=_SHOWN, total=len(found))
                            if len(found) > _SHOWN else "")

    def _row(self, fact):
        row = QFrame()
        row.setObjectName("memoryRow")
        box = QHBoxLayout(row)
        box.setContentsMargins(0, 12, 0, 12)
        box.setSpacing(16)
        if fact["id"] == self._editing:
            self.edited = QLineEdit(fact["text"])
            self.edited.setMaxLength(MAX_SAVED_CHARS)
            self.edited.setAccessibleName(ui_extra("Correct what is remembered"))
            self.edited.returnPressed.connect(lambda: self.correct(fact["id"]))
            box.addWidget(self.edited, 1)
            for name, action in ((ui_extra("Save"), lambda: self.correct(fact["id"])), (ui_extra("Cancel"), lambda: self.edit(None))):
                button = QPushButton(name)
                button.setAutoDefault(False)
                button.clicked.connect(action)
                box.addWidget(button)
            return row
        texts = QVBoxLayout()
        texts.setSpacing(4)
        text = QLabel(fact["text"])
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        texts.addWidget(text)
        line = QHBoxLayout()
        line.setSpacing(6)
        detail = QLabel(" · ".join((ui_extra(_KINDS[fact["kind"]]), *((ui_extra("Saved"),) if fact["saved"] else ()),
                                    _day(fact["said"]))))
        detail.setObjectName("memoryDetail")
        line.addWidget(detail)
        chat = next(((session, title) for session in fact["chats"] if (title := self._title_of(session))), None)
        if chat is not None:
            source = QPushButton(chat[1].replace("&", "&&"))
            source.setObjectName("memorySource")
            source.setAutoDefault(False)
            source.setCursor(Qt.CursorShape.PointingHandCursor)
            source.setToolTip(ui_extra("Open the chat where you said this"))
            source.clicked.connect(lambda: self._open(chat[0]))
            line.addWidget(source)
        line.addStretch()
        texts.addLayout(line)
        box.addLayout(texts, 1)
        edit = QPushButton(ui_extra("Edit"))
        edit.setObjectName("memoryEdit")
        edit.setAutoDefault(False)
        edit.setAccessibleDescription(fact["text"])
        edit.clicked.connect(lambda: self.edit(fact["id"]))
        box.addWidget(edit, 0, Qt.AlignmentFlag.AlignVCenter)
        forget = QPushButton(ui_extra("Forget"))
        forget.setObjectName("memoryForget")
        forget.setAutoDefault(False)
        forget.setAccessibleDescription(fact["text"])
        forget.clicked.connect(lambda: self.forget(fact["id"]))
        box.addWidget(forget, 0, Qt.AlignmentFlag.AlignVCenter)
        return row

    def _open(self, session):
        self.accept()
        self.chat_requested.emit(session)

    def edit(self, identity):
        position = self.area.verticalScrollBar().value()
        self._editing = identity
        self.show_facts()
        self.area.widget().adjustSize()
        self.area.verticalScrollBar().setValue(position)
        if identity is not None:
            self.edited.setFocus()

    def _change(self, change, notice):
        """Apply one change and show the result where the user was. Return whether it worked."""
        position = self.area.verticalScrollBar().value()
        try:
            change()
        except ValueError as error:  # Its message says what to do.
            self.notice.setText(ui_extra(str(error)))
            return False
        except Exception as error:
            log.warning("What is remembered could not be changed (%s).", type(error).__name__)
            self.reload()
            self.notice.setText(ui_extra("This could not be saved. Try again."))
            return False
        self.reload()
        self.area.widget().adjustSize()
        self.area.verticalScrollBar().setValue(position)
        self.notice.setText(notice)
        return True

    def add(self):
        if self._change(lambda: self._memory.save(self.new_text.text()),
                        ui_extra("Added. It is used in every folder and with every connection.")):
            self.new_text.clear()

    def correct(self, identity):
        self._change(lambda: self._memory.correct(identity, self.edited.text()), ui_extra("Corrected."))

    def forget(self, identity):
        self._change(lambda: self._memory.forget(identity), ui_extra("Forgotten. Your chats stay as they are."))

    def forget_everything(self):
        if confirm(self, ui_extra("Forget everything?"), ui_extra(
                "O.R.S.I. will forget all of this and will not look at anything you said until now. Your chats stay as they "
                "are, and she starts remembering again from your next message. This can't be undone.")):
            self._change(self._memory.forget_everything, ui_extra("Forgotten. Your chats stay as they are."))
