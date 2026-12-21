"""Windows workstation controls. The Shell icon outlives individual profiles."""
import winreg
from ctypes import wintypes
from pathlib import Path

from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QMenu, QMessageBox

from app.ui.instance import installation_name
from app.ui.windows_notifications import WindowsNotifications


class SignInLaunch:
    key = r"Software\Microsoft\Windows\CurrentVersion\Run"

    def __init__(self, root):
        self.name = installation_name(root)
        self.launcher = Path(root).resolve() / "ORSI.exe"
        self.command = f'"{self.launcher}"'

    def enabled(self):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.key) as key:
                value, kind = winreg.QueryValueEx(key, self.name)
        except FileNotFoundError:
            return False
        if kind != winreg.REG_SZ or value != self.command:
            raise OSError("Unrecognized sign-in entry.")
        return True

    def set_enabled(self, enabled):
        if self.enabled() == enabled:
            return
        if enabled and (not self.launcher.is_file() or len(self.command) > 260):
            raise OSError("Launcher unavailable.")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self.key, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, self.name, 0, winreg.REG_SZ, self.command)
            else:
                winreg.DeleteValue(key, self.name)


class WorkstationTray(WindowsNotifications):
    def __init__(self, root, activate, quit_requested):
        super().__init__(None)
        self.user.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user.SetForegroundWindow.restype = wintypes.BOOL
        self.sign_in = SignInLaunch(root)
        self.menu = QMenu(self)
        self.open_action = self.menu.addAction("Open O.R.S.I.")
        self.open_action.triggered.connect(activate)
        self.launch_action = self.menu.addAction("Launch at Windows sign-in")
        self.launch_action.setCheckable(True)
        self.launch_action.triggered.connect(self._set_launch)
        self.menu.addSeparator()
        self.quit_action = self.menu.addAction("Quit O.R.S.I.")
        self.quit_action.triggered.connect(quit_requested)
        self.clicked.connect(activate)
        self.context_requested.connect(self._show_menu)

    def _show_menu(self):
        if self._closed or self.menu.isVisible():
            return
        try:
            self.launch_action.setChecked(self.sign_in.enabled())
            self.launch_action.setEnabled(True)
        except OSError:
            self.launch_action.setEnabled(False)
        self.user.SetForegroundWindow(self.hwnd)
        self.menu.popup(QCursor.pos())

    def _set_launch(self, enabled):
        try:
            self.sign_in.set_enabled(enabled)
        except OSError:
            self.launch_action.setChecked(not enabled)
            QMessageBox.warning(None, "O.R.S.I.", "Windows sign-in launch could not be changed.")

    def shutdown(self):
        self.menu.hide()
        super().shutdown()
