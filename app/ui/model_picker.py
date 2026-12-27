"""Choose a provider and one of its models from the composer."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QHBoxLayout, QListWidget, QListWidgetItem, QVBoxLayout

from app.settings.paths import PATHS
from app.ui.localization import QFrame, QLabel, QLineEdit, QToolButton, ui_text
from app.ui.motion import OpeningFade
from app.ui.subscription import SubscriptionPanel
from app.ui.theme_runtime import apply_theme_style, theme_color

PROVIDERS = {
    "local": ("This PC", "Runs on this computer. Nothing is sent to a provider."),
    "cloud": ("OpenAI API", "Billed by use to your API key."),
    "subscription": ("ChatGPT", ""),
    "claude": ("Claude", ""),
}
WIDTH, HEIGHT, RAIL = 380, 420, 56
PLAN_ROWS = 4  # Every plan shows this many models at once, so switching between plans never changes the height.
LOGO = Path(__file__).with_name("assets") / "openai.svg"
# Anthropic has to agree before anybody passes its logo on, so O.R.S.I. ships without it. A file that the user put
# here themself is shown on this PC only. The state folder is never committed or packaged.
CLAUDE_LOGO = PATHS.root / "state" / "logos" / "claude.svg"


def _own_logo(ink):
    """The user's own Claude logo in the given ink, or None when there is none to draw."""
    try:
        data = CLAUDE_LOGO.read_bytes() if CLAUDE_LOGO.stat().st_size <= 65_536 else b""
    except OSError:
        return None
    logo = QSvgRenderer(data.replace(b"#d9dde3", ink.name().encode("ascii"))) if data else None
    return logo if logo is not None and logo.isValid() else None


def provider_icon(widget, provider, size=18, ink=None):
    """The provider's logo, or a small drawing of our own, in the colors of the theme."""
    scale = 3
    pixmap = QPixmap(size * scale, size * scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size * scale / 20, size * scale / 20)
    ink = QColor(theme_color(widget, "#dedee0", "text") if ink is None else ink)
    painter.setPen(QPen(ink, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    if provider == "local":
        painter.drawRoundedRect(QRectF(2.5, 3.5, 15, 10), 2, 2)
        painter.drawLine(QPointF(10, 13.5), QPointF(10, 16.5))
        painter.drawLine(QPointF(6.5, 16.5), QPointF(13.5, 16.5))
    elif provider == "cloud":
        path = QPainterPath(QPointF(6, 15.5))
        path.cubicTo(1.5, 15.5, 1, 9.5, 5.2, 9)
        path.cubicTo(5.5, 4, 12.5, 3, 13.8, 7.8)
        path.cubicTo(19, 7.6, 19.4, 15.5, 14.5, 15.5)
        path.closeSubpath()
        painter.drawPath(path)
    elif provider == "claude":
        logo = _own_logo(ink)
        if logo is not None:
            logo.render(painter, QRectF(1, 1, 18, 18))
        else:
            # A speech bubble of our own, which cannot be taken for anybody's logo.
            painter.drawRoundedRect(QRectF(2.5, 3.5, 15, 10.5), 3, 3)
            painter.drawPolyline([QPointF(6.5, 14), QPointF(6.5, 17.2), QPointF(10, 14)])
            for x in (6.8, 10, 13.2):
                painter.drawPoint(QPointF(x, 8.8))
    else:
        logo = QSvgRenderer(LOGO.read_bytes().replace(b"#d9dde3", ink.name().encode("ascii")))
        logo.render(painter, QRectF(1, 1, 18, 18))
    painter.end()
    pixmap.setDevicePixelRatio(scale)
    return QIcon(pixmap)


class ModelPicker(QFrame):
    """A popup beside the plain selector. The selector keeps the choices, so both always agree."""

    def __init__(self, selector, links):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.selector, self.provider = selector, None
        self.plan_height = 0
        self.setObjectName("modelPicker")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAccessibleName(ui_text("Provider and model"))
        apply_theme_style(self, STYLE)
        self.opening = OpeningFade(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.rail = QVBoxLayout()
        self.rail.setContentsMargins(8, 10, 8, 10)
        self.rail.setSpacing(6)
        self.buttons = {}
        for provider, (name, _) in PROVIDERS.items():
            button = QToolButton(self)
            button.setObjectName("modelProvider")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setFixedSize(40, 40)
            button.setIconSize(QSize(22, 22))
            button.setToolTip(ui_text(name))
            button.setAccessibleName(ui_text(name))
            button.clicked.connect(lambda _=False, provider=provider: self.show_provider(provider))
            self.rail.addWidget(button)
            self.buttons[provider] = button
        self.rail.addStretch(1)
        layout.addLayout(self.rail)
        body = QVBoxLayout()
        body.setContentsMargins(12, 12, 12, 12)
        body.setSpacing(8)
        self.title = QLabel(self)
        self.title.setObjectName("modelProviderName")
        self.search = QLineEdit(self)
        self.search.setObjectName("modelSearch")
        self.search.setPlaceholderText(ui_text("Search models"))
        self.search.setAccessibleName(ui_text("Search models"))
        self.search.setMaxLength(100)
        self.search.textChanged.connect(self._fill)
        self.search.installEventFilter(self)
        self.models = QListWidget(self)
        self.models.setObjectName("modelChoices")
        self.models.setAccessibleName(ui_text("Models"))
        self.models.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.models.itemClicked.connect(self._choose)
        self.models.itemActivated.connect(self._choose)
        self.note = QLabel(self)
        self.note.setObjectName("settingsDescription")
        self.note.setWordWrap(True)
        self.accounts = {mode: SubscriptionPanel(link, compact=True, parent=self) for mode, link in links.items()}
        self.search.setFixedHeight(28)
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(self.title)
        head.addStretch(1)
        head.addWidget(self.search, 3)
        self.title.setFixedHeight(28)  # The same with and without the search beside it.
        body.addLayout(head)
        body.addWidget(self.models)
        body.addStretch(1)
        body.addWidget(self.note)
        for account in self.accounts.values():
            body.addWidget(account)
        layout.addLayout(body, 1)
        self.setFixedWidth(WIDTH)
        for link in links.values():
            link.changed.connect(self._refresh)

    def _refresh(self):
        if self.isVisible():
            self.show_provider(self.provider)

    def _entries(self, provider):
        for index in range(self.selector.count()):
            mode, _, model = str(self.selector.itemData(index) or "").partition(":")
            if mode == provider and model:
                yield index, self.selector.itemText(index)

    def providers(self, modes):
        """Show these, also without a sign-in or model, so that is explained and not hidden."""
        for provider, button in self.buttons.items():
            button.setVisible(provider in modes)
            button.setIcon(provider_icon(self.selector, provider, 22))

    def show_provider(self, provider):
        self.provider = provider
        self.buttons[provider].setChecked(True)
        name, note = PROVIDERS[provider]
        self.title.setText(ui_text(name))
        self.note.setText(ui_text(note) if note else "")
        self.note.setVisible(bool(note))
        for mode, account in self.accounts.items():
            account.setVisible(mode == provider)
        self.search.setVisible(sum(1 for _ in self._entries(provider)) > 6)
        self._fill()
        self._fit()

    def _fit(self):
        """As tall as its content, standing on the selector it belongs to."""
        self.models.setVisible(self.models.count() > 0)
        rows = [self.models.sizeHintForRow(row) for row in range(self.models.count())]
        plan = self.provider in self.accounts
        self.models.setFixedHeight(PLAN_ROWS * max(rows) + 2 * self.models.frameWidth() if plan and rows else
                                   min(260, 4 + sum(max(34, row) for row in rows)))
        self.layout().activate()
        if plan and rows:
            self.plan_height = self.layout().sizeHint().height()
        self.setFixedHeight(max(self.plan_height if plan else 0, sum(not button.isHidden() for button in self.buttons.values()) * 46 + 14, min(HEIGHT, self.layout().sizeHint().height())))
        bounds = self.selector.screen().availableGeometry()
        anchor = self.selector.mapToGlobal(QPoint(self.selector.width(), 0))
        x = max(bounds.left(), min(anchor.x() - self.width(), bounds.right() - self.width() + 1))
        self.move(x, max(bounds.top(), anchor.y() - self.height() - 8))

    def _fill(self):
        query = self.search.text().strip().casefold() if self.search.isVisibleTo(self) else ""
        self.models.clear()
        for index, name in self._entries(self.provider):
            if query not in name.casefold():
                continue
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, index)
            self.models.addItem(item)
            if index == self.selector.currentIndex():
                item.setIcon(_check(self.selector))
                self.models.setCurrentItem(item)
            else:
                item.setIcon(_check(self.selector, visible=False))
        if self.models.currentItem() is None and self.models.count():
            self.models.setCurrentRow(0)
        self.models.scrollToItem(self.models.currentItem())

    def _choose(self, item):
        index = item.data(Qt.ItemDataRole.UserRole)
        self.hide()
        self.selector.setCurrentIndex(index)

    def reveal(self):
        self.search.clear()
        mode = str(self.selector.currentData() or "").partition(":")[0]
        self.show_provider(mode if mode in self.buttons else "local")
        self.show()
        (self.search if self.search.isVisible() else self.models).setFocus(Qt.FocusReason.PopupFocusReason)

    def mousePressEvent(self, event):  # noqa: N802
        if not self.rect().contains(event.position().toPoint()):
            if self.selector.rect().contains(self.selector.mapFromGlobal(event.globalPosition().toPoint())):
                # Otherwise the selector gets this click too and opens the picker again. Qt clears this at each opening.
                self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
            self.hide()
            event.accept()
            return
        super().mousePressEvent(event)

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self.search and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self.models.setFocus()
                step = 1 if event.key() == Qt.Key.Key_Down else -1
                self.models.setCurrentRow(max(0, min(self.models.count() - 1, self.models.currentRow() + step)))
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self.models.currentItem() is not None:
                    self._choose(self.models.currentItem())
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        shape = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        painter.setPen(theme_color(self, "#35393f", "border"))
        painter.setBrush(theme_color(self, "#202328", "surface"))
        painter.drawRoundedRect(shape, 16, 16)
        painter.drawLine(QPointF(RAIL + .5, 12), QPointF(RAIL + .5, self.height() - 12))


def _check(widget, *, visible=True):
    pixmap = QPixmap(42, 42)
    pixmap.fill(Qt.GlobalColor.transparent)
    if visible:
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(theme_color(widget, "#74b6ff", "accent")), 4.8, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPolyline([QPointF(9, 22), QPointF(18, 31), QPointF(33, 13)])
        painter.end()
    pixmap.setDevicePixelRatio(3)
    icon = QIcon()
    for mode in (QIcon.Mode.Normal, QIcon.Mode.Selected):
        icon.addPixmap(pixmap, mode)
    return icon


STYLE = """
QFrame#modelPicker { background: transparent; border: none; }
QFrame#subscriptionPanel { background: transparent; border: none; }
QLabel { background: transparent; border: none; font-family: Saira; }
QLabel#modelProviderName { color: #f4f6fb; font-size: 15px; font-weight: 600; }
QLabel#settingsDescription { color: #a7adb7; font-size: 12px; }
QToolButton#modelProvider { background: transparent; border: none; border-radius: 10px; }
QToolButton#modelProvider:hover { background: #3e4551; }
QToolButton#modelProvider:checked { background: #414753; }
QLineEdit#modelSearch {
    background: #262a33; color: #dedee0; border: 1px solid #4b505d; border-radius: 8px;
    padding: 2px 10px; font-family: Saira; font-size: 13px;
}
QListWidget#modelChoices {
    background: transparent; color: #dedee0; border: none; outline: none; font-family: Saira; font-size: 13px;
}
QListWidget#modelChoices::item { min-height: 32px; padding: 0 8px; border-radius: 6px; }
QListWidget#modelChoices::item:hover { background: #3e4551; }
QListWidget#modelChoices::item:selected { background: #414753; color: #f4f6fb; }
QPushButton {
    background: #414753; color: #f4f6fb; border: none; border-radius: 8px; padding: 7px 12px;
    font-family: Saira; font-size: 13px;
}
QPushButton:hover { background: #4b5261; }
QPushButton:disabled { color: #777d8b; }
QListWidget#modelChoices QScrollBar:vertical { width: 6px; margin: 4px 0; }
QListWidget#modelChoices QScrollBar::handle:vertical { background: #657385; border: none; border-radius: 2px; margin: 0 1px; min-height: 28px; }
"""
