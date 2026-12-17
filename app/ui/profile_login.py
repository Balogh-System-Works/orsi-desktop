"""Profile setup and login, separate from the settings navigation."""
from app.ui.localization import ui_text, QFrame, QLabel, QScrollArea, QWidget

from PySide6.QtCore import QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QFont, QPainter
from PySide6.QtWidgets import QVBoxLayout

from app.ui.profile_loading import ProfileBackdrop
from app.ui.theme_runtime import apply_theme_style, apply_theme_tree, controller_for, theme_color
from app.vault.types import ProfileNotFound, RecoveryRequired

LOGIN_TINT = "#090c15"

_LOGIN_PAGE_STYLE = """
QWidget#personalProfilePage QLabel#loginProfileSummary {
    background: transparent; border: none; padding: 0; color: #b9c2d0; font-size: 16px;
}
QWidget#personalProfilePage QLabel#loginFieldLabel { color: #e4e5eb; font-size: 16px; }
QWidget#personalProfilePage QLabel#loginOptionsHeading { color: #a2afc1; font-size: 16px; }
QWidget#personalProfilePage QLineEdit { font-size: 18px; border-radius: 8px; padding: 8px 10px; }
QWidget#personalProfilePage QLineEdit:focus { border-color: #505050; outline: none; }
QWidget#personalProfilePage QPushButton { font-size: 16px; padding: 6px 14px; }
QWidget#personalProfilePage QPushButton:focus { border-color: #505050; outline: none; }
QWidget#personalProfilePage QLabel#profileFeedback {
    background: #252d41; border: 1px solid #505050; border-radius: 6px;
    padding: 10px 12px; color: #f0c5bb; font-size: 16px;
}
QWidget#personalProfilePage QPushButton#loginPrimary {
    background: #3b5675; border-color: #686868; color: #f4f6fb; font-size: 18px; font-weight: 500;
}
QWidget#personalProfilePage QPushButton#loginPrimary:hover { background: #46658a; }
QWidget#personalProfilePage QPushButton#loginPrimary:pressed { background: #304761; }
QWidget#personalProfilePage QPushButton#loginPrimary:focus { border-color: #686868; outline: none; }
QWidget#personalProfilePage QPushButton#loginMore,
QWidget#personalProfilePage QPushButton#loginMore:hover,
QWidget#personalProfilePage QPushButton#loginMore:pressed,
QWidget#personalProfilePage QPushButton#loginMore:checked {
    background: transparent; border: none; padding: 2px 0;
    color: #b9c2d0; font-size: 18px; font-weight: 400; text-decoration: underline;
}
QWidget#personalProfilePage QPushButton#loginMore:focus { color: #e4e5eb; }
"""


def _render_form(panel, masks):
    """Keep the original panel pixels in memory, after both credentials have been cleared."""
    page = panel.page
    with QSignalBlocker(page.password), QSignalBlocker(page.recovery):
        try:
            # Let the original edits paint their own mask glyphs, focus, selection
            # and scrolling. Only inert stand-ins exist during this synchronous render.
            for edit, (length, cursor, start, selected) in zip((page.password, page.recovery), masks):
                edit.setText("•" * length)
                if selected and cursor == start:
                    edit.setSelection(start + selected, -selected)
                elif selected:
                    edit.setSelection(start, selected)
                else:
                    edit.setCursorPosition(cursor)
            # Capture only the login rectangle. Qt composites the caret and
            # antialiased glyphs against their actual backgrounds here.
            return panel.window().grab(panel.geometry())
        finally:
            page.password.setText("")
            page.recovery.setText("")


class ProfileLoginPanel(QFrame):
    def __init__(self, page, parent):
        super().__init__(parent)
        self.setObjectName("profileLoginPanel")
        self.setAccessibleName(ui_text('Profile login'))
        self.page = page
        self._masked_form = None
        if page.compact_login:
            self._center_login_controls(page)
        font = self.font()
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
        self.setFont(font)
        page._theme_focus_border_role = "border"
        apply_theme_style(page, page._theme_style_source + _LOGIN_PAGE_STYLE)
        # Replace the chat workspace in the locked window, keeping header controls above it.
        parent._content.parentWidget().hide()
        self.backdrop = ProfileBackdrop(parent._root)
        parent._root.layout().addWidget(self.backdrop, 1)
        self.backdrop.lower()
        apply_theme_style(self, """
            QFrame#profileLoginPanel { background: transparent; border: none; }
            QFrame#profileLoginPanel QWidget { font-family: Saira; color: #e4e5eb; font-size: 16px; }
            QFrame#profileLoginPanel QLabel { background: transparent; font-size: 16px; }
            QFrame#profileLoginPanel QLabel#loginHeading { font-size: 30px; font-weight: 500; }
            QFrame#profileLoginPanel QLabel#loginSubtitle { color: #b9c2d0; font-size: 16px; }
            QWidget#loginContent { background: transparent; }
            QFrame#profileLoginPanel QScrollArea,
            QFrame#profileLoginPanel QScrollArea > QWidget > QWidget { background: transparent; border: none; }
            QFrame#profileLoginPanel QScrollBar:vertical { width: 5px; background: transparent; }
            QFrame#profileLoginPanel QScrollBar::handle:vertical { background: #657385; border-radius: 2px; min-height: 28px; }
            QFrame#profileLoginPanel QScrollBar::add-line:vertical,
            QFrame#profileLoginPanel QScrollBar::sub-line:vertical { height: 0; }
            QFrame#profileLoginPanel QScrollBar::add-page:vertical,
            QFrame#profileLoginPanel QScrollBar::sub-page:vertical { background: transparent; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(36, 32, 36, 32)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("loginContent")
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(28)
        body.setAlignment(Qt.AlignmentFlag.AlignTop)
        header = QVBoxLayout()
        header.setSpacing(8)
        heading = QLabel(ui_text('Create your profile') if page.setup_required else
                         ui_text('Finish profile deletion') if page.manager.deletion_pending else
                         ui_text('Profile deleted') if page.manager.profile_deleted else
                         ui_text('Profile not found') if isinstance(page.location_error, ProfileNotFound) else
                         ui_text('Profile needs recovery') if isinstance(page.location_error, RecoveryRequired) else
                         ui_text('Profile unavailable') if page.location_error is not None else
                         ui_text('Unlock your profile') if page.manager.encrypted else ui_text('Open your personal profile'))
        heading.setObjectName("loginHeading")
        self.heading = heading
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        heading.setWordWrap(True)
        header.addWidget(heading)
        subtitle = QLabel(ui_text('Set up your personal profile to get started.') if page.setup_required else
                          ui_text('Some profile locations still need to be removed.') if page.manager.deletion_pending else
                          ui_text('Create or select a profile, or continue without a profile.') if page.manager.profile_deleted else
                          ui_text('Choose how to continue, or reconnect its drive and check again.') if page.location_error is not None else
                          ui_text('Enter your password or recovery key to continue.') if page.manager.encrypted else
                          ui_text('Open your profile to continue.') if page.manager.locator is not None else
                          ui_text('Select a profile to continue.'))
        subtitle.setWordWrap(True)
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setObjectName("loginSubtitle")
        if not page.compact_login:
            header.addWidget(subtitle)
        else:
            subtitle.deleteLater()
        body.addLayout(header)
        body.addWidget(page)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)
        apply_theme_tree(self)
        page.login_layout_changed.connect(self.fit_to_parent)
        parent.theme_controller.changed.connect(self.fit_to_parent)
        self.fit_to_parent()

    @staticmethod
    def _center_login_controls(page):
        # Change only the locked login instance; the shared profile workspace
        # retains its own layouts, spacing and typography.
        root = QWidget.layout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)
        for caption in page.findChildren(QLabel, "loginFieldLabel"):
            if caption.buddy() is page.password:
                root.removeWidget(caption)
                caption.hide()
                caption.deleteLater()
        def center(layout):
            for index in range(layout.count()):
                item = layout.itemAt(index)
                if item.widget() in (page.unlock_button, page.more_button):
                    layout.setAlignment(item.widget(), Qt.AlignmentFlag.AlignHCenter)
                elif item.layout() is not None:
                    center(item.layout())
        center(root)
        page.password.setFixedHeight(52)
        page.unlock_button.setFixedHeight(48)

    def fit_to_parent(self):
        parent = self.parentWidget()
        if self._masked_form is None:
            self._fit_content(parent)
        self.move((parent.width() - self.width()) // 2, max(44, (parent.height() - self.height()) // 2))

    def _fit_content(self, parent):
        self.scroll.widget().ensurePolished()
        # Recompute the page before its container: More/Less changes its hint.
        page_layout = QWidget.layout(self.page)
        page_layout.invalidate()
        page_layout.activate()
        self.page.updateGeometry()
        self.scroll.widget().layout().activate()
        minimum = 300 if self.page.compact_login else 280
        preferred_height = max(minimum, self.scroll.widget().sizeHint().height() + 56)
        self.resize(min(480, parent.width() - 32), min(preferred_height, parent.height() - 72))

    def focus_password(self):
        field = getattr(self.page, "password", None)
        if field is not None:
            field.setFocus()
            self.scroll.ensureWidgetVisible(field)
        elif hasattr(self.page, "create_profile"):
            self.page.create_profile.setFocus()
            self.scroll.ensureWidgetVisible(self.page.create_profile)

    def prepare_unlock(self, masks):
        self.setAccessibleDescription(ui_text('Opening personal profile'))
        if self.page.compact_login and self.page.manager.encrypted:
            self._masked_form = _render_form(self, masks)
            self.scroll.hide()
        self.setEnabled(False)

    def surface_color(self):
        controller = controller_for(self)
        if controller and "dialog_surface" in controller.current.palette:
            tint = theme_color(self, LOGIN_TINT, "dialog_surface")
        else:
            tint = theme_color(self, LOGIN_TINT, "settings_bottom")
            tint.setAlpha(min(tint.alpha(), 232))
        return tint

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        if self._masked_form is not None:
            painter.drawPixmap(0, 0, self._masked_form)
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(self.surface_color())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(self.rect()), 16, 16)
