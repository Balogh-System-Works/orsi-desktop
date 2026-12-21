"""Settings → About. Only the two button actions can start update work."""
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout

from app.runtime import desktop_update as updates
from app.settings.paths import PATHS
from app.ui.localization import QLabel, QMessageBox, QWidget, ui_extra
from app.ui.settings_layout import SettingsButton


class _Result(QObject):
    finished = Signal(object, str)


class _Check(QRunnable):
    def __init__(self, protected, approved):
        super().__init__()
        self.protected = protected
        self.approved = approved
        self.result = _Result()

    def run(self):
        try:
            revision = updates.check(PATHS.root, self.protected, self.approved)
        except updates.UpdateError as error:
            self.result.finished.emit(None, str(error))
        except Exception:
            self.result.finished.emit(None, updates.REPAIR)
        else:
            self.result.finished.emit(revision, "")


def _idle(window):
    if getattr(window, "threads", None) and window.threads.siblings_busy(window):
        return False
    return not (window._closing or window.thread is not None or window._settings_busy
                or window._history_list_thread is not None or window.attachment_tray.thread is not None
                or window.skill_settings_page.thread is not None or window._voice_view_active
                or window._dictation is not None or window._approval_panel is not None
                or getattr(window, "_profile_locked", False))


class UpdateControls(QWidget):
    def __init__(self, window):
        super().__init__()
        self.desktop = window
        self.offer = self.job = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 16, 0, 20)
        layout.setSpacing(10)
        self.status = QLabel(ui_extra("Not checked"))
        self.status.setObjectName("settingName")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.check_button = SettingsButton(ui_extra("Check for updates"))
        self.install_button = SettingsButton(ui_extra("Update and restart"))
        self.install_button.hide()
        self.check_button.clicked.connect(self._check)
        self.install_button.clicked.connect(self._confirm)
        buttons.addWidget(self.check_button)
        buttons.addWidget(self.install_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        disclosure = QLabel(ui_extra("Checking connects directly to GitHub. O.R.S.I. never checks "
                                     "automatically or collects update telemetry."))
        disclosure.setObjectName("settingsDescription")
        disclosure.setWordWrap(True)
        layout.addWidget(disclosure)

    def _check(self):
        self._start(None)

    def _confirm(self):
        offer = self.offer
        if not offer or self.job or not self._ready():
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle(ui_extra("Update and restart"))
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(ui_extra("Install revision {revision}?", revision=offer.target[:12]))
        dialog.setInformativeText(ui_extra("O.R.S.I. will close, recheck GitHub, update its application files, "
                                           "verify the runtime and restart. Setup may download dependencies."))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if dialog.exec() == QMessageBox.StandardButton.Yes and self.offer is offer and self._ready():
            self._start(offer)

    def _ready(self):
        if _idle(self.desktop):
            return True
        self.status.setText(ui_extra("Update blocked. Finish active tasks and close voice sessions, then check again."))
        self.install_button.hide()
        self.offer = None
        return False

    def _start(self, approved):
        if self.job or self.desktop._closing:
            return
        self.offer = None
        self.install_button.hide()
        self.check_button.setEnabled(False)
        self.status.setText(ui_extra("Preparing to restart…") if approved else ui_extra("Checking for updates…"))
        manager = getattr(self.desktop, "_profile_manager", None)
        self.job = _Check(tuple(manager.known_roots) if manager else (), approved)
        self.job.result.finished.connect(self._finish, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(self.job)

    @Slot(object, str)
    def _finish(self, revision, message):
        job, self.job = self.job, None
        if self.desktop._closing:
            return
        self.check_button.setEnabled(True)
        if message:
            self.status.setText(ui_extra(message))
        elif job.approved:
            if self._ready():
                self.desktop.pending_update = revision
                self.desktop.close()
        elif not revision.count:
            self.status.setText(ui_extra("Up to date · {revision}", revision=revision.current[:12]))
        else:
            self.offer = revision
            self.status.setText(ui_extra("Update available · {current} → {target}\nIncoming commits · {count}\n{changes}",
                current=revision.current[:12], target=revision.target[:12], count=revision.count,
                changes="\n".join("• " + line for line in revision.summaries)))
            self.install_button.show()
