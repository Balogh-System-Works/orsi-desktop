"""Desktop-only controls for using O.R.S.I. from a phone's browser."""
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QLineEdit, QVBoxLayout

from app.session.access import MAX_PASSWORD, MIN_PASSWORD
from app.ui.localization import QPushButton, QWidget, ui_extra
from app.ui.notification_settings import NotificationSwitch
from app.ui.profile_layout import FeedbackLabel
from app.ui.settings_layout import settings_row
from app.vault.types import VaultError


class WebAccessControls(QWidget):
    """Hidden until an unlocked profile binds its server. Off until the user turns it on."""
    def __init__(self):
        super().__init__()
        self.server = None
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        self.toggle = NotificationSwitch(self)
        self.toggle.setAccessibleName(ui_extra("Phone access"))
        self.toggle.setAccessibleDescription(ui_extra(
            "Lets a browser on your Tailscale network use your threads after signing in with the web password. "
            "It has the same permissions as this window. Locking the profile signs everyone out."))
        self.toggle.use_description_as_tooltip()
        settings_row(box, ui_extra("Phone access"), ui_extra("Use O.R.S.I. from your phone through Tailscale"),
                     self.toggle, control_size=(44, 24))
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setMaxLength(MAX_PASSWORD)
        self.password.setAccessibleName(ui_extra("Web password"))
        settings_row(box, ui_extra("Web password"), ui_extra(
            "Only for the browser. Use at least {count} characters, not your profile password.", count=MIN_PASSWORD),
            self.password)
        self.save = QPushButton(ui_extra("Save web password"))
        settings_row(box, ui_extra("Change web password"), ui_extra("Signs out every browser"), self.save)
        self.sign_out = QPushButton(ui_extra("Sign out everywhere"))
        settings_row(box, ui_extra("Signed-in browsers"), "", self.sign_out)
        self.feedback = FeedbackLabel()
        self.feedback.setObjectName("settingsDescription")
        self.feedback.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addSpacing(10)
        box.addWidget(self.feedback)
        self._error = ""
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.sync)
        self.toggle.clicked.connect(self._select)
        self.save.clicked.connect(self._save)
        self.password.returnPressed.connect(self._save)
        self.sign_out.clicked.connect(self._sign_out)
        self.hide()

    def bind(self, server):
        self.server = server
        self.setVisible(server is not None)
        self.sync()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._error = ""
        self.sync()
        self._timer.start(1000)

    def hideEvent(self, event):  # noqa: N802
        self._timer.stop()
        self.password.clear()
        super().hideEvent(event)

    def _attempt(self, action, message):
        try:
            action()
        except (OSError, ValueError, RuntimeError, VaultError):
            self._error = message
        else:
            self._error = ""
        self.sync()

    def _select(self, enabled):
        def select():
            self.server.access.select(enabled)
            self.server.apply()
        self._attempt(select, ui_extra("Phone access could not be changed."))

    def _save(self):
        value = self.password.text()
        self.password.clear()
        if len(value) < MIN_PASSWORD:
            self._error = ui_extra("Use at least {count} characters.", count=MIN_PASSWORD)
            return self.sync()
        self._attempt(lambda: self.server.access.set_password(value), ui_extra("The web password could not be saved."))

    def _sign_out(self):
        self._attempt(self.server.access.sign_out_all, "")

    def sync(self):
        if self.server is None:
            return
        access, usable = self.server.access, not self.server.access.load_error
        self.toggle.setChecked(access.enabled)  # Only a click saves a choice.
        self.toggle.setEnabled(usable and (access.has_password or access.enabled))
        self.password.setEnabled(usable)
        self.password.setPlaceholderText(ui_extra("Saved") if access.has_password else ui_extra("Not set"))
        self.save.setEnabled(usable)
        count = access.signed_in
        self.sign_out.setEnabled(count > 0)
        self.sign_out.setText(ui_extra("Sign out everywhere ({count})", count=count) if count else ui_extra("No browser is signed in"))
        self.feedback.setText(self._error or self._status(access))

    def _status(self, access):
        if access.load_error:
            return ui_extra("The saved phone access settings can't be read, so it stays off.")
        if not access.has_password:
            return ui_extra("Set a web password to turn on phone access.")
        if not access.enabled:
            return ""
        state, port, name = self.server.state, self.server.port, self.server.addresses.name
        if state == "port":
            return ui_extra("Another program is using port {port}. Close it, then turn phone access off and on.", port=port)
        if state != "on":
            return ui_extra("Starting…")
        if not name:
            return ui_extra("Ready on this computer at http://localhost:{port}. Tailscale wasn't found or isn't connected.", port=port)
        return ui_extra("Your phone's address is https://{name}. It works once Tailscale Serve points to port {port}.",
                        name=name, port=port)
