"""The two movable, profile-owned edges of the Desktop chat surface."""
from html import escape
from pathlib import Path
from time import monotonic
from typing import NamedTuple

from PySide6.QtCore import Qt, Signal, QEvent, QPoint, QPointF, QSignalBlocker, QSize, QTimer, QRect, QRectF
from PySide6.QtGui import QIcon, QTransform, QPainter, QFont, QColor, QPen, QPainterPath, QPixmap
from PySide6.QtWidgets import (QFrame, QLabel, QListWidget, QListWidgetItem, QPushButton,
                               QVBoxLayout, QHBoxLayout, QScrollArea, QWidget, QSizePolicy, QLineEdit,
                               QStyledItemDelegate, QStyle, QToolTip)

from app.ui.backdrop_blur import gaussian_backdrop
from app.ui.localization import ui_text
from app.ui.model_picker import PROVIDERS, provider_icon
from app.ui.observability import UNKNOWN
from app.ui.subscription import UsageRow
from app.ui.theme_runtime import apply_theme_style, theme_icon, theme_color


_STYLE = """
QFrame#rail, QFrame#rail QWidget {background:transparent; border:none; font-family:Saira;}
QFrame#rail QLabel {color:#ebedf4; font-size:13px; border:none;}
QFrame#rail QLabel#caption {font-size:12px; color:#a6aebe;}
QFrame#rail QLabel#section {color:#afb9cc; font-size:11px; font-weight:600; letter-spacing:1px;}
QFrame#rail QPushButton {border:none; padding:6px; border-radius:7px; color:#cfd6e5; font-size:13px;}
QFrame#rail QPushButton:hover {background:#343e50;}
QFrame#rail QScrollArea {border:none; outline:none;}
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


_NAV_STYLE = """
QFrame#navigation, QFrame#navigation QWidget {background:transparent; border:none; font-family:Saira; color:#c6cbd5;}
QFrame#navigation #threadSearch {border:1px solid #687485; border-radius:7px; padding:0 6px; font-size:15px;}
QFrame#navigation #threadSearch:focus {border:1px solid #91bfe0;}
QFrame#navigation QListWidget {outline:none; font-size:15px;}
QFrame#navigation QPushButton {border-radius:6px; font-size:14px;}
QFrame#navigation QPushButton#finishedThreads {text-align:left; padding-left:22px; font-size:13px; font-weight:600;}
QFrame#navigation QPushButton:focus {background:rgba(185,197,213,28);}
QFrame#navigation QScrollBar:vertical {width:4px;}
QFrame#navigation QScrollBar::handle:vertical {background:#657385; border-radius:2px; min-height:24px;}
QFrame#navigation QScrollBar::handle:vertical:disabled {background:transparent;}
QFrame#navigation QScrollBar::add-line:vertical, QFrame#navigation QScrollBar::sub-line:vertical {height:0;}
"""


_SEARCH = Qt.ItemDataRole.UserRole + 1
_ROW = Qt.ItemDataRole.UserRole + 2
_MOVED_ROW_SECONDS = 0.5  # Presses on a row ignored after it moves, and moves credited to the user's own input.


class ThreadRow(NamedTuple):
    identity: str
    title: str
    status: str
    unread: bool
    directory: str | None
    active: bool = False
    pinned: bool = False
    elapsed: int | None = None  # Final run time while a stopped thread is unopened or asks a question.
    unfinished: bool = False  # The user has not finished this thread.
    temporary: bool = False  # It is never saved.
    provider: str | None = None  # Who answers in it, where that is known.

    @property
    def can_finish(self):
        """Whether the row shows the Finish button. Pinned and temporary threads use the menu."""
        return self.unfinished and not self.temporary and not self.active and not self.pinned and self.status != "Draft"

    @property
    def shows_provider(self):
        """Finished threads stay plain."""
        return self.provider in PROVIDERS and (self.active or self.unfinished)


def finish_area(rect):
    """On the title line, above the provider."""
    return QRect(rect.right() - 25, rect.top() + 2, 24, 24)


def provider_area(rect):
    """The lower right corner, whatever the thread is doing."""
    return QRect(rect.right() - 19, rect.top() + 27, 14, 14)


def duration(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m {seconds:02}s"


def paint_pin(painter, center):
    painter.save()
    painter.translate(center)
    painter.rotate(40)
    painter.setPen(QPen(painter.pen().color(), 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPolyline([QPointF(*point) for point in
                          ((-3, -6), (3, -6), (2, -5), (2, -1), (4, 1.5), (-4, 1.5), (-2, -1), (-2, -5), (-3, -6))])
    painter.drawLine(QPointF(0, 1.5), QPointF(0, 6))
    painter.restore()


def paint_check(painter, area, hovered):
    painter.save()
    ink = painter.pen().color()
    if hovered:
        fill = QColor(ink)
        fill.setAlpha(40)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(area, 6, 6)
    else:
        ink.setAlpha(150)
    painter.setPen(QPen(ink, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.translate(QRectF(area).center())
    painter.drawPolyline([QPointF(-4.5, 0.5), QPointF(-1.5, 3.5), QPointF(4.5, -3.5)])
    painter.restore()


class ThreadDelegate(QStyledItemDelegate):
    pointer = None  # Mouse position over the list, for the Finish button's highlight.

    def __init__(self, parent=None):
        super().__init__(parent)
        self.logos = {}  # A running thread is drawn every second.

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect
        font = QFont(option.font)
        font.setPixelSize(11)
        painter.setFont(font)
        ink = option.palette.text().color()
        painter.setPen(ink)
        align = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft

        def draw(text, area):
            painter.drawText(area, align, painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, area.width()))

        if not index.data(Qt.ItemDataRole.UserRole):
            line = QColor(ink)
            line.setAlpha(50)
            offset = 2 if index.flags() & Qt.ItemFlag.ItemIsEnabled else 8
            painter.fillRect(rect.x() + 4, rect.y() + offset, rect.width() - 8, 1, line)
            folder = index.data(Qt.ItemDataRole.AccessibleDescriptionRole)
            if folder:
                theme_icon(option.widget, "folder").paint(painter, rect.x() + 5, rect.y() + 15, 14, 14)
                draw(folder, rect.adjusted(24, 10, -6, 0))
            painter.restore()
            return

        row, indent, started = index.data(_ROW)
        status = row.status
        selected = option.state & QStyle.StateFlag.State_Selected
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            fill = QColor(ink)
            fill.setAlpha(25 if selected else 14)
            painter.setBrush(fill)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 10, 10)
            painter.setPen(ink)
        waiting = not row.active and (row.unread or row.elapsed is not None)
        if status == "Running" or waiting:
            painter.setPen(QPen(QColor("#e5b93c" if waiting else "#34ae39"), 1.3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if waiting and status == "Question":
                font.setPixelSize(17)
                font.setWeight(QFont.Weight.Bold)
                painter.setFont(font)
                painter.drawText(QRectF(rect.x() + 3, rect.center().y() - 11, 19, 22), Qt.AlignmentFlag.AlignCenter, "?")
            else:
                painter.drawEllipse(rect.x() + 9, rect.center().y() - 4, 7, 7)
            painter.setPen(ink)
        elapsed = monotonic() - started if status == "Running" else row.elapsed
        text = status if elapsed is None else f"{status} · {duration(elapsed)}"
        if row.temporary:
            text = "Temporary · " + text
        if row.pinned:
            paint_pin(painter, QRectF(finish_area(rect)).center())
        elif row.can_finish:
            button_area = finish_area(rect)
            paint_check(painter, button_area, self.pointer is not None and button_area.contains(self.pointer))
        area = rect.adjusted(22 if indent else 5, 0, -5, 0)
        below = area.adjusted(1, 24, 0, -2)
        if row.shows_provider:
            place = provider_area(rect)
            key = row.provider, ink.name()
            if key not in self.logos:
                self.logos[key] = provider_icon(option.widget, row.provider, place.width(), ink)
            painter.setOpacity(0.8)
            self.logos[key].paint(painter, place)
            painter.setOpacity(1)
            below.setRight(place.left() - 6)
        font.setPixelSize(15)
        font.setWeight(QFont.Weight.DemiBold if indent or row.unread else QFont.Weight.Normal)
        painter.setFont(font)
        draw(row.title, area.adjusted(0, 0, -23 if row.pinned or row.can_finish else 0, -20))
        font.setPixelSize(11)
        font.setWeight(QFont.Weight.Normal)
        painter.setFont(font)
        if status in {"Awaiting approval", "Failed", "Interrupted"}:
            painter.setPen(theme_color(option.widget, "#ffbf78"))
        draw(("●  " if row.unread and row.active else "") + text, below)
        painter.restore()


class FinishedToggle(QPushButton):
    def __init__(self, expanded):
        super().__init__()
        self.setObjectName("finishedThreads")
        self.setAccessibleName("Finished threads")
        # Clicking must not leave the keyboard focus highlight behind.
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setCheckable(True)
        self.setChecked(expanded)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(self.palette().buttonText().color(), 1.5))
        painter.translate(11, self.height() // 2)
        if self.isChecked():
            painter.rotate(90)
        painter.drawLine(-2, -4, 2, 0)
        painter.drawLine(2, 0, -2, 4)
        painter.end()


class Navigation(QFrame):
    picked = Signal(str)
    menu_requested = Signal(str, QPoint)
    finish_requested = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("navigation")
        self.setFixedWidth(230)
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(4, 59, 4, 0)
        self.layout_box.setSpacing(0)
        search_row = QHBoxLayout()
        search_row.setContentsMargins(4, 0, 4, 6)
        self.search = QLineEdit()
        self.search.setObjectName("threadSearch")
        self.search.setFixedHeight(32)
        self.search.setPlaceholderText("Search...")
        self.search.setAccessibleName("Search threads and workspaces")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter)
        search_row.addWidget(self.search)
        self.layout_box.addLayout(search_row)
        self.items = QListWidget()
        self.items.setAccessibleName("Threads")
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Reserve the scrollbar's width so separators and rows keep their length when it is not needed.
        self.items.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        bar = self.items.verticalScrollBar()
        bar.setEnabled(False)
        bar.rangeChanged.connect(lambda low, high: bar.setEnabled(high > low))
        self.items.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.items.itemClicked.connect(self._pick)
        self.items.itemActivated.connect(self._pick)
        self.layout_box.addWidget(self.items, 1)
        self.finished_expanded = False
        self.finished_header = None
        self.signature = None
        self.running = {}
        self.moved = {}
        self.dropped = False
        self.finishing = None
        self.last_input = float("-inf")
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.items.viewport().update)
        self.delegate = ThreadDelegate(self)
        self.items.setItemDelegate(self.delegate)
        apply_theme_style(self, _NAV_STYLE)
        self.items.installEventFilter(self)
        self.items.viewport().installEventFilter(self)

    def clear(self):
        self.timer.stop()
        self.running.clear()
        self.moved.clear()
        self.finishing = None
        self.finished_header = None
        self.items.clear()
        self.search.clear()
        self.finished_expanded = False
        self.signature = None

    def note_input(self):
        """Rows that move right after the user's own press or Enter are expected."""
        self.last_input = monotonic()

    def _just_moved(self, item):
        return bool(item) and monotonic() - self.moved.get(
            item.data(Qt.ItemDataRole.UserRole), float("-inf")) < _MOVED_ROW_SECONDS

    def _finish_target(self, point):
        """The thread whose Finish button is at this position."""
        item = self.items.itemAt(point)
        if item and item.data(Qt.ItemDataRole.UserRole) and item.data(_ROW)[0].can_finish \
                and finish_area(self.items.visualItemRect(item)).contains(point):
            return item.data(Qt.ItemDataRole.UserRole)
        return None

    def _track_pointer(self, point):
        view = self.items.viewport()
        hovered = point is not None and self._finish_target(point) is not None
        if hovered or self.delegate.pointer is not None:
            view.update()
        self.delegate.pointer = point if hovered else None
        view.setCursor(Qt.CursorShape.PointingHandCursor if hovered else Qt.CursorShape.ArrowCursor)

    def eventFilter(self, watched, event):  # noqa: N802
        kind = event.type()
        if kind == QEvent.Type.ContextMenu:
            if event.reason() == event.Reason.Mouse:
                item = self.items.itemAt(self.items.viewport().mapFromGlobal(event.globalPos()))
                position = event.globalPos()
                if self.dropped or self._just_moved(item):
                    return True
            else:
                item = self.items.currentItem()
                position = item and self.items.viewport().mapToGlobal(self.items.visualItemRect(item).center())
            identity = item and not item.isHidden() and item.data(Qt.ItemDataRole.UserRole)
            if identity:
                self.menu_requested.emit(identity, position)
            return True
        if watched is self.items.viewport():
            if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
                self.finishing = None
                self.dropped = self._just_moved(self.items.itemAt(event.position().toPoint()))
                if self.dropped:
                    self.last_input = float("-inf")
                    return True
                if event.button() == Qt.MouseButton.LeftButton:
                    self.finishing = self._finish_target(event.position().toPoint())
                    if self.finishing:
                        return True
                # A right click opens the menu without highlighting a thread that is not open.
                return event.button() == Qt.MouseButton.RightButton
            if kind == QEvent.Type.MouseButtonRelease and self.dropped:
                return True
            if kind == QEvent.Type.MouseMove and event.buttons() and (self.dropped or self.finishing):
                return True  # Dragging after such a press must not select other rows.
            if self.finishing and kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                identity, self.finishing = self.finishing, None
                if self._finish_target(event.position().toPoint()) == identity:
                    # The next row moves under the pointer. Do not let a double click finish or open it too.
                    self.last_input = float("-inf")
                    self.finish_requested.emit(identity)
                return True
            if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
                self._track_pointer(event.position().toPoint())
            elif kind == QEvent.Type.HoverLeave:
                self._track_pointer(None)
            elif kind == QEvent.Type.ToolTip and self._finish_target(event.pos()):
                QToolTip.showText(event.globalPos(), "Finish thread", self.items.viewport())
                return True
        return super().eventFilter(watched, event)

    def _tops(self):
        items = (self.items.item(index) for index in range(self.items.count()))
        return {item.data(Qt.ItemDataRole.UserRole): self.items.visualItemRect(item).top()
                for item in items if item.data(Qt.ItemDataRole.UserRole) and not item.isHidden()}

    def _toggle_finished(self, expanded):
        self.finished_expanded = expanded
        self.filter()

    def filter(self):
        query = self.search.text().strip().casefold()
        heading = None
        finished = False
        matches = 0
        for i in range(self.items.count()):
            item = self.items.item(i)
            if not item.data(Qt.ItemDataRole.UserRole):
                if item is self.finished_header:
                    finished = True
                    heading = None
                else:
                    heading = item
                    heading.setHidden(True)
                continue
            match = query in item.data(_SEARCH)
            if finished and match:
                matches += 1
            visible = match and (not finished or self.finished_expanded)
            item.setHidden(not visible)
            if visible and heading is not None:
                heading.setHidden(False)
        if self.finished_header is not None:
            toggle = self.items.itemWidget(self.finished_header)
            toggle.setText(f"Finished threads  ({matches})")
            toggle.setToolTip("Hide finished threads" if self.finished_expanded else "Show finished threads")
            self.finished_header.setHidden(not matches)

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
                else:
                    self.items.setCurrentRow(-1)  # The empty composer has no history row.
            self.signature = signature
            return
        first = self.signature is None
        moved = first or current != self.signature[1]
        tops = self._tops()
        self.signature = signature
        scroll = self.items.verticalScrollBar().value()
        previous, self.running = self.running, {}
        with QSignalBlocker(self.items):
            self.items.clear()
            self.finished_header = None
            for section, rows in groups:
                if section == "Finished" and rows:
                    self.finished_header = QListWidgetItem(self.items)
                    self.finished_header.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    self.finished_header.setData(Qt.ItemDataRole.AccessibleTextRole, section)
                    self.finished_header.setSizeHint(QSize(180, 34))
                    toggle = FinishedToggle(self.finished_expanded)
                    toggle.toggled.connect(self._toggle_finished)
                    self.items.setItemWidget(self.finished_header, toggle)
                last_directory = None
                for index, row in enumerate(rows):
                    row = ThreadRow(*row)
                    identity, title, directory = row.identity, row.title, row.directory
                    # Pinned threads stay one compact block; their folder remains in the tooltip.
                    folder = None if section == "Pinned" else directory
                    if folder != last_directory or (index == 0 and section != "Finished"):
                        heading = QListWidgetItem(self.items)
                        heading.setFlags(Qt.ItemFlag.NoItemFlags)
                        heading.setData(Qt.ItemDataRole.AccessibleTextRole, section)
                        heading.setSizeHint(QSize(180, 34 if folder else 18))
                        if folder:
                            heading.setData(Qt.ItemDataRole.AccessibleDescriptionRole, Path(directory).name or directory)
                            heading.setToolTip("<qt>" + escape(directory) + "</qt>")
                    last_directory = folder
                    item = QListWidgetItem(self.items)
                    if row.status == "Completed" and not row.unfinished:
                        row = row._replace(status="Finished")
                    if row.active:
                        self.running[identity] = previous.get(identity, monotonic())
                    item.setData(Qt.ItemDataRole.UserRole, identity)
                    item.setData(_SEARCH, ((directory or "No workspace") + " " + title).casefold())
                    indent = bool(directory) or section != "Finished"
                    item.setData(_ROW, (row, indent, self.running.get(identity)))
                    item.setData(Qt.ItemDataRole.AccessibleTextRole,
                                 title + ", " + row.status + (", Pinned" if row.pinned else ""))
                    item.setSizeHint(QSize(180, 46))
                    item.setToolTip("<qt>" + escape(title) + ("<br>" + escape(directory) if directory else "")
                                    + ("<br>" + escape(ui_text(PROVIDERS[row.provider][0])) if row.shows_provider else "") + "</qt>")
                    if identity == current:
                        self.items.setCurrentItem(item)
        if self.running:
            if not self.timer.isActive():
                self.timer.start()
        else:
            self.timer.stop()
        self.filter()
        self.items.verticalScrollBar().setValue(scroll)
        if moved and self.items.currentItem() and not self.items.currentItem().isHidden():
            self.items.scrollToItem(self.items.currentItem())
        now = monotonic()
        self.moved = {key: at for key, at in self.moved.items() if now - at < _MOVED_ROW_SECONDS}
        if not first and now - self.last_input >= _MOVED_ROW_SECONDS:
            self.moved.update((key, now) for key, top in self._tops().items() if tops.get(key) != top)


_INSPECTOR_HEIGHT = 342


class Inspector(QFrame):
    def __init__(self, parent, hide, refresh):
        super().__init__(parent)
        self.setObjectName("rail")
        self.setAccessibleName("Inspector")
        self.setFixedWidth(278)
        self.setMaximumHeight(_INSPECTOR_HEIGHT)
        self._glass = None
        panel = QVBoxLayout(self)
        panel.setContentsMargins(19, 56, 30, 14)
        panel.setSpacing(5)
        apply_theme_style(self, _STYLE)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        panel.addWidget(scroll, 1)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(1, 4, 5, 0)
        layout.setSpacing(4)
        self.fields = {}
        for key in ("Runtime", "Active", "CPU", "RAM", "Storage", "Review", "Cache hits"):
            value = self.fields[key] = label(UNKNOWN)
            value.setWordWrap(True)
            row = QHBoxLayout()
            caption = label(key, "caption")
            caption.setFixedWidth(70)
            row.addWidget(caption, 0, Qt.AlignmentFlag.AlignTop)
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            row.addWidget(value, 1)
            layout.addLayout(row)
        layout.addSpacing(2)
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        layout.addWidget(line)
        layout.addSpacing(2)
        layout.addWidget(label("SOURCES & REFERENCES", "section"))
        sources = self.fields["Sources"] = label(UNKNOWN)
        sources.setWordWrap(True)
        layout.addWidget(sources)
        layout.addStretch()

        # Outside the scrolled part, so it stays in view.
        self.plan = QWidget()
        plan = QVBoxLayout(self.plan)
        plan.setContentsMargins(1, 2, 5, 4)
        plan.setSpacing(7)
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        plan.addWidget(line)
        plan.addWidget(label("PLAN USAGE", "section"))
        self.plan_rows = [UsageRow(role="caption", short=True) for _ in range(2)]
        for row in self.plan_rows:
            plan.addWidget(row)
        self.plan.hide()
        panel.addWidget(self.plan)

        actions = QHBoxLayout()
        self.refresh = button("Refresh inspector", "Refresh readings and sources")
        self.refresh.clicked.connect(refresh)
        actions.addWidget(self.refresh, 1)
        collapse = button("›", "Hide inspector")
        collapse.setFixedSize(28, 28)
        collapse.clicked.connect(hide)
        actions.addWidget(collapse)
        panel.addLayout(actions)

    def invalidate_background(self):
        self._glass = None
        self.update()

    def paintEvent(self, event):  # noqa: N802
        surface = self.parentWidget()
        card = QRectF(self.rect()).adjusted(1, 44, -13, -4)
        if card.isEmpty():
            return
        # Sample only wallpaper at quarter resolution, once per layout or theme.
        source = card.translated(self.pos())
        key = (surface.size(), source, self.devicePixelRatioF())
        if self._glass is None or self._glass[0] != key:
            sample = QPixmap((card.size() / 4).toSize().expandedTo(QSize(1, 1)))
            sample.fill(Qt.GlobalColor.transparent)
            with QPainter(sample) as canvas:
                canvas.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                surface.paint_background_region(canvas, QRectF(sample.rect()), source)
            self._glass = key, gaussian_backdrop(sample, 6)
        glass = self._glass[1]
        shape = QPainterPath()
        shape.addRoundedRect(card, 22, 22)
        tint = theme_color(self, "#101214", "surface")
        tint.setAlpha(96)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.setClipPath(shape)
            painter.drawPixmap(card, glass, QRectF(glass.rect()))
            painter.fillPath(shape, tint)

    def show_plan(self, windows):
        """What is used of the subscription. Without one, the card keeps its size and content."""
        for index, row in enumerate(self.plan_rows):
            row.setVisible(index < len(windows))
            if index < len(windows):
                row.show_window(windows[index])
        self.plan.setVisible(bool(windows))
        height = _INSPECTOR_HEIGHT
        if windows:
            for text in self.plan.findChildren(QLabel):
                text.ensurePolished()
            self.plan.layout().activate()
            height += self.plan.sizeHint().height() + self.layout().spacing()
        self.setMaximumHeight(height)

    def show_values(self, values):
        for key, text in values.items():
            field = self.fields[key]
            if key == "Sources":
                # Qt can paint an unbroken path outside a word-wrapped label.
                # Keep the full plain value accessible without interpreting markup.
                field.ensurePolished()
                field.setAccessibleName(text)
                field.setToolTip("<qt>" + escape(text) + "</qt>" if text else "")
                width = 212
                text = "\n".join(field.fontMetrics().elidedText(line, Qt.TextElideMode.ElideMiddle, width)
                                 for line in text.splitlines())
            if field.text() != text:
                field.setText(text)
