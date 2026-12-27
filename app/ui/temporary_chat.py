"""The switch under an empty message box that makes a chat temporary."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from app.ui.localization import ui_extra
from app.ui.theme_runtime import apply_theme_style

_STYLE = """
QWidget#temporaryChat {background:transparent;}
QPushButton {color:#a6aebe; background:transparent; border:1px solid #3a4050; border-radius:14px; padding:5px 16px; font-size:13px;}
QPushButton:hover {color:#dce2ee; border:1px solid #687485;}
QPushButton:focus {border:1px solid #91bfe0;}
QPushButton:checked {color:#dce2ee; background:#243247; border:1px solid #91bfe0;}
QLabel {color:#a6aebe; background:transparent; font-size:12px;}
"""


class TemporaryChatControl(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("temporaryChat")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.button = QPushButton(ui_extra("Temporary chat"))
        self.button.setCheckable(True)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setToolTip(ui_extra("Not saved, and not used for memory"))
        layout.addWidget(self.button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.note = QLabel(ui_extra("This chat is erased when you end it, lock your profile or close O.R.S.I. "
                                    "It does not use or add to memory."))
        self.note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.note)
        apply_theme_style(self, _STYLE)
        self.temporary = False
        self.note.hide()
        self.hide()

    def bind(self, temporary, toggle):
        self.temporary = temporary
        self.button.setChecked(temporary)
        self.note.setVisible(temporary)

        def clicked():
            self.button.setChecked(self.temporary)  # Each chat is one or the other. The click opens another.
            toggle()
        self.button.clicked.connect(clicked)
