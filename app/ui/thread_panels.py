"""The two movable, profile-owned edges of the Desktop chat surface."""
from html import escape
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QSignalBlocker, QSize
from PySide6.QtGui import QIcon, QTransform
from PySide6.QtWidgets import (QFrame, QLabel, QListWidget, QListWidgetItem, QPushButton,
                               QVBoxLayout, QHBoxLayout, QScrollArea, QWidget, QSizePolicy, QLineEdit)

from app.ui.observability import UNKNOWN
from app.ui.theme_runtime import apply_theme_style


_STYLE = """
QFrame#rail {background:#15171c; border:1px solid #2a2d35; border-radius:12px;}
QFrame#rail QWidget {background:transparent;}
QFrame#rail QLabel {color:#ebedf4; font-size:13px; border:none;}
QFrame#rail QLabel#heading {font-size:16px; font-weight:600;}
QFrame#rail QLabel#caption {font-size:12px; color:#a6aebe;}
QFrame#rail QLabel#section {color:#afb9cc; font-size:11px; font-weight:600; letter-spacing:1px;}
QFrame#rail QLabel#live {font-size:12px; color:#8fcaac;}
QFrame#rail QLabel#attention {font-size:12px; color:#ffbf78;}
QFrame#rail QPushButton {border:none; padding:6px; border-radius:7px; color:#cfd6e5; font-size:13px;}
QFrame#rail QPushButton#new {background:#262b35; text-align:left; padding-left:12px; color:#f0f3ff;}
QFrame#rail QPushButton:hover, QFrame#rail QPushButton#new:hover {background:#343e50;}
QFrame#rail QLineEdit {border:1px solid #30343e; border-radius:7px; color:#dce2ee; padding:6px; font-size:13px;}
QFrame#rail QLineEdit:focus {border:1px solid #91bfe0;}
QFrame#rail QListWidget, QFrame#rail QScrollArea {border:none; outline:none;}
QFrame#rail QListWidget::item {border-radius:8px; padding:0px;}
QFrame#rail QListWidget::item:hover {background:#222630;}
QFrame#rail QListWidget::item:selected {background:#2b3445; border:1px solid #465975;}
QFrame#rail QFrame#line {background:#30343e; border:none;}
QFrame#rail QScrollBar:vertical {background:transparent; width:5px;}
QFrame#rail QScrollBar::handle:vertical {background:#444956; border-radius:2px; min-height:24px;}
QFrame#rail QScrollBar::add-line:vertical, QFrame#rail QScrollBar::sub-line:vertical {height:0px;}
"""


def label(text="", role=""):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(role)
    widget.setText(text)
    widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return widget


def button(text, tip):
    widget = QPushButton(text)
    widget.setToolTip(tip)
    widget.setAccessibleName(tip)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    return widget


def inspector_icon(view):
    source = view.history_button
    pixmap = source.icon().pixmap(source.iconSize())
    view.inspect_button.setIconSize(source.iconSize())
    view.inspect_button.setIcon(QIcon(pixmap.transformed(QTransform().scale(-1, 1))))


class Rail(QFrame):
    def __init__(self, parent, width, title, hide):
        super().__init__(parent)
        self.setObjectName("rail")
        self.setFixedWidth(width)
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(12, 45, 12, 14)
        self.layout_box.setSpacing(8)
        row = QHBoxLayout()
        row.addWidget(label(title, "heading"), 1)
        collapse = button("‹" if title == "Threads" else "›", "Hide " + title.lower())
        collapse.setFixedSize(28, 28)
        collapse.clicked.connect(hide)
        row.addWidget(collapse)
        self.layout_box.addLayout(row)
        apply_theme_style(self, _STYLE)


class Navigation(Rail):
    picked = Signal(str)

    def __init__(self, parent, hide, create, rename):
        super().__init__(parent, 230, "Threads", hide)
        self.create = button("＋   New thread", "New thread in this workspace")
        self.create.setObjectName("new")
        self.create.clicked.connect(create)
        self.layout_box.addWidget(self.create)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Find a thread")
        self.search.setAccessibleName("Search threads and workspaces")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter)
        self.layout_box.addWidget(self.search)
        self.items = QListWidget()
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.items.itemClicked.connect(self._pick)
        self.items.itemActivated.connect(self._pick)
        self.layout_box.addWidget(self.items, 1)
        self.suggest = button("Suggest title", "Use the selected model to suggest a name from the first message")
        self.layout_box.addWidget(self.suggest)
        actions = QHBoxLayout()
        self.rename = button("Rename", "Rename selected thread")
        self.rename.clicked.connect(rename)
        actions.addWidget(self.rename)
        self.release = button("Close thread", "Close this view and keep its history")
        actions.addWidget(self.release)
        self.layout_box.addLayout(actions)
        self.signature = None

    def filter(self):
        query = self.search.text().strip().casefold()
        heading = None
        for i in range(self.items.count()):
            item = self.items.item(i)
            if not item.data(Qt.ItemDataRole.UserRole):
                heading = item
                heading.setHidden(True)
                continue
            match = query in item.data(Qt.ItemDataRole.UserRole + 1)
            item.setHidden(not match)
            if match:
                heading.setHidden(False)

    def _pick(self, item):
        identity = item.data(Qt.ItemDataRole.UserRole)
        if identity:
            self.picked.emit(identity)

    def populate(self, groups, current):
        signature = (groups, current)
        if signature == self.signature:
            return
        if self.signature and self.signature[0] == groups:
            # Selection alone never reorders or rebuilds the list.
            with QSignalBlocker(self.items):
                for index in range(self.items.count()):
                    item = self.items.item(index)
                    if item.data(Qt.ItemDataRole.UserRole) == current:
                        self.items.setCurrentItem(item)
                        break
            self.signature = signature
            return
        moved = self.signature is None or current != self.signature[1]
        self.signature = signature
        scroll = self.items.verticalScrollBar().value()
        with QSignalBlocker(self.items):
            self.items.clear()
            for section, rows in groups:
                if not rows:
                    continue
                heading = QListWidgetItem(self.items)
                heading.setFlags(Qt.ItemFlag.NoItemFlags)
                heading.setData(Qt.ItemDataRole.AccessibleTextRole, section)
                heading.setSizeHint(QSize(180, 39))
                group = label(section, "section")
                group.setContentsMargins(6, 8, 0, 0)
                self.items.setItemWidget(heading, group)
                for identity, title, status, unread, directory in rows:
                    item = QListWidgetItem(self.items)
                    workspace = (Path(directory).name or directory) if directory else ""
                    detail = f"{status} · {workspace}" if workspace else status
                    item.setData(Qt.ItemDataRole.UserRole, identity)
                    item.setData(Qt.ItemDataRole.UserRole + 1, ((directory or "No workspace") + " " + title).casefold())
                    item.setData(Qt.ItemDataRole.AccessibleTextRole, title + ", " + detail)
                    item.setSizeHint(QSize(180, 57))
                    row = QWidget()
                    layout = QVBoxLayout(row)
                    layout.setContentsMargins(10, 6, 8, 6)
                    layout.setSpacing(1)
                    name = label()
                    layout.addWidget(name)
                    role = "live" if status == "Running" else (
                        "attention" if status in {"Awaiting approval", "Failed", "Interrupted"} else "caption")
                    caption = label("", role)
                    layout.addWidget(caption)
                    self.items.setItemWidget(item, row)
                    name.ensurePolished()
                    caption.ensurePolished()
                    name.setText(name.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 177))
                    caption.setText(caption.fontMetrics().elidedText(("●  " if unread else "") + detail,
                                                                  Qt.TextElideMode.ElideRight, 177))
                    tip = "<qt>" + escape(title) + ("<br>" + escape(directory) if directory else "") + "</qt>"
                    item.setToolTip(tip)
                    row.setToolTip(tip)
                    if identity == current:
                        self.items.setCurrentItem(item)
        self.filter()
        self.items.verticalScrollBar().setValue(scroll)
        if moved and self.items.currentItem():
            self.items.scrollToItem(self.items.currentItem())


class Inspector(Rail):
    def __init__(self, parent, hide, refresh):
        super().__init__(parent, 238, "Inspector", hide)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.layout_box.addWidget(scroll, 1)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(1, 4, 5, 0)
        layout.setSpacing(7)
        self.fields = {}
        for title, keys in (
                ("HOST", ("Runtime", "Active", "CPU", "RAM", "Storage", "Review")),
                ("SELECTED THREAD", ("Status", "Progress", "Mode", "Model", "Tokens", "Context est.", "Cache hits")),
                ("WORKSPACE", ("Directory", "Branch", "Changes")),
                ("SOURCES & REFERENCES", ("Sources",))):
            if self.fields:
                layout.addSpacing(5)
                line = QFrame()
                line.setObjectName("line")
                line.setFixedHeight(1)
                layout.addWidget(line)
                layout.addSpacing(5)
            layout.addWidget(label(title, "section"))
            for key in keys:
                value = self.fields[key] = label(UNKNOWN)
                value.setWordWrap(True)
                value.setMinimumWidth(1)
                if key in {"Sources", "Directory"}:
                    layout.addWidget(value)
                    continue
                row = QHBoxLayout()
                caption = label(key, "caption")
                caption.setFixedWidth(70)
                row.addWidget(caption, 0, Qt.AlignmentFlag.AlignTop)
                value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
                row.addWidget(value, 1)
                layout.addLayout(row)
        layout.addStretch()
        defaults = label("Model and reply preferences apply here and set defaults for new threads.", "caption")
        defaults.setWordWrap(True)
        layout.addWidget(defaults)
        self.refresh = button("Refresh inspector", "Refresh workspace and usage")
        self.refresh.clicked.connect(refresh)
        self.layout_box.addWidget(self.refresh)

    def show_values(self, values):
        for key, text in values.items():
            field = self.fields[key]
            if key in {"Directory", "Branch", "Changes", "Sources", "Model"}:
                # Qt can paint an unbroken path outside a word-wrapped label.
                # Keep the full plain value accessible without interpreting markup.
                field.ensurePolished()
                field.setAccessibleName(text)
                field.setToolTip("<qt>" + escape(text) + "</qt>" if text else "")
                width = 196 if key in {"Directory", "Sources"} else 120
                text = "\n".join(field.fontMetrics().elidedText(line, Qt.TextElideMode.ElideMiddle, width)
                                 for line in text.splitlines())
            if field.text() != text:
                field.setText(text)
