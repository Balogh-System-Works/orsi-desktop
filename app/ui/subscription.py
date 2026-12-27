"""The user's subscription in the window: sign-in, what is left of the plan, and its privacy note."""
from __future__ import annotations

from datetime import datetime
import logging
from threading import Thread

from PySide6.QtCore import QObject, QRectF, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QPainter
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout

from app.inference.engine import InferenceUnavailable
from app.ui.localization import QFrame, QLabel, QWidget, ui_text
from app.ui.settings_layout import SettingsButton
from app.ui.theme_runtime import theme_color

log = logging.getLogger(__name__)


def window_name(minutes):
    if minutes == 300:
        return ui_text("5-hour limit")
    if minutes == 10_080:
        return ui_text("Weekly limit")
    if minutes and minutes % 1440 == 0:
        return ui_text("{count}-day limit", count=minutes // 1440)
    return ui_text("{count}-hour limit", count=round(minutes / 60)) if minutes else ui_text("Plan limit")


def reset_time(timestamp, now=None):
    try:
        moment = datetime.fromtimestamp(timestamp)
    except (OSError, OverflowError, TypeError, ValueError):
        return ""
    now = now or datetime.now()
    if moment <= now:
        return ""
    return moment.strftime("%H:%M" if moment.date() == now.date() else "%d %b, %H:%M")


class SubscriptionLink(QObject):
    """Carries account changes to the window's thread and runs account work beside it."""
    changed = Signal()
    _open = Signal(str)

    def __init__(self, account, parent=None):
        super().__init__(parent)
        self.account = account
        self.busy = False
        self.message = ""
        self._open.connect(self._open_page)
        self._stop = account.observe(self._notify)

    @Slot(str)
    def _open_page(self, url):
        QDesktopServices.openUrl(QUrl(url))

    def _notify(self):
        try:
            self.changed.emit()
        except RuntimeError:
            pass  # The window was closed while the account changed.

    def close(self):
        self._stop()

    def _run(self, action):
        if self.busy:
            return
        self.busy, self.message = True, ""
        self.changed.emit()

        def work():
            try:
                action()
            except InferenceUnavailable as error:
                self.message = str(error)
            except Exception as error:
                log.warning("A subscription action failed (%s).", type(error).__name__)
                self.message = "That did not work. Try again."
            self.busy = False
            self._notify()
        Thread(target=work, name="orsi-subscription-action", daemon=True).start()

    def sign_in(self):
        def begin():
            page = self.account.sign_in()
            if page:  # Claude Code opens its page itself.
                self._open.emit(page)
        self._run(begin)

    def cancel(self):
        self._run(self.account.cancel_sign_in)

    def sign_out(self):
        self._run(self.account.sign_out)

    def refresh(self):
        # Claude Code may be signed in already. O.R.S.I. finds out by asking it.
        if (self.account.signed_in or self.account.finds_sign_in) and not self.account.signing_in:
            self.account.refresh()


class UsageBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(5)
        self.used = 0

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme_color(self, "#3b4046", "border"))
        painter.drawRoundedRect(QRectF(self.rect()), 2.5, 2.5)
        if self.used:
            painter.setBrush(theme_color(self, "#ff8f8f", "error") if self.used >= 100 else
                             theme_color(self, "#f0b35a", "warning") if self.used >= 80 else
                             theme_color(self, "#74b6ff", "accent"))
            painter.drawRoundedRect(QRectF(0, 0, max(5., self.width() * self.used / 100), self.height()), 2.5, 2.5)


class UsageRow(QWidget):
    def __init__(self, parent=None, *, role="settingsDescription", short=False):
        super().__init__(parent)
        self.short = short
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        line = QHBoxLayout()
        self.name, self.detail, self.bar = QLabel(), QLabel(), UsageBar()
        for label in (self.name, self.detail):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setObjectName(role)
        line.addWidget(self.name)
        line.addStretch(1)
        line.addWidget(self.detail)
        layout.addLayout(line)
        layout.addWidget(self.bar)

    def show_window(self, window):
        reset = reset_time(window.resets_at)
        self.name.setText(window_name(window.minutes))
        full = (ui_text("{used}% used · resets {time}", used=window.used_percent, time=reset) if reset
                else ui_text("{used}% used", used=window.used_percent))
        self.detail.setText(ui_text("{used}% · resets {time}", used=window.used_percent, time=reset)
                            if self.short and reset else full)
        self.setToolTip(str(full) if self.short else "")
        self.bar.used = window.used_percent
        self.bar.setAccessibleName(str(self.name.text()) + ": " + str(full))
        self.bar.update()


OFFERS = {
    "ChatGPT": ("Use your ChatGPT plan instead of an API key.", "Sign in with ChatGPT",
        "Uses your ChatGPT plan through OpenAI's Codex program, which must be installed on this PC. "
        "You sign in on OpenAI's page, and Codex keeps the sign-in. OpenAI can receive chat context, "
        "attachments, tool results and inspection images. Memory does not work in this mode yet."),
    "Claude": ("Use your Claude plan instead of an API key.", "Sign in with Claude",
        "Uses your Claude plan through Anthropic's Claude Code, which must be installed on this PC. O.R.S.I. uses the "
        "account that Claude Code is signed in with, in every O.R.S.I. profile of this Windows user. Claude Code works "
        "with its own tools, and your approval settings apply to each of them. Anthropic can receive chat context, "
        "attachments, tool results and the path of the working folder. Voice, images and memory do not work with "
        "Claude yet."),
}


class SubscriptionPanel(QFrame):
    """Sign-in, for Settings and the model picker. Settings shows the usage too, as the inspector does."""

    def __init__(self, link, *, compact=False, parent=None):
        super().__init__(parent)
        self.link, self.compact = link, compact
        self.setObjectName("subscriptionPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0 if compact else 12, 0, 0 if compact else 12)
        layout.setSpacing(8)
        head = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setObjectName("settingsDescription" if compact else "settingName")
        self.button = SettingsButton()
        self.button.clicked.connect(self._act)
        head.addWidget(self.status, 1)
        head.addWidget(self.button)
        layout.addLayout(head)
        self.rows = [] if compact else [UsageRow(self), UsageRow(self)]
        for row in self.rows:
            layout.addWidget(row)
        self.feedback = QLabel()
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback.setWordWrap(True)
        self.feedback.setObjectName("settingsDescription")
        layout.addWidget(self.feedback)
        if not compact:
            notice = QLabel(ui_text(OFFERS[link.account.provider_name][2]))
            notice.setWordWrap(True)
            notice.setObjectName("settingsDescription")
            layout.addWidget(notice)
            self.notice = notice
        link.changed.connect(self.sync)
        self.sync()

    def _act(self):
        account = self.link.account
        if account.signing_in:
            self.link.cancel()
        elif account.signed_in:
            self.link.sign_out()
        else:
            self.link.sign_in()

    def sync(self):
        account, link = self.link.account, self.link
        if account.signing_in:
            status, action = ui_text("Finish signing in on the page that opened in your browser."), ui_text("Cancel")
        elif account.signed_in:
            plan = (account.plan or "").replace("_", " ").title()
            status = ui_text("Signed in · {plan} plan", plan=plan) if plan else ui_text("Signed in")
            action = ui_text("Sign out")
        else:
            offer = OFFERS[account.provider_name]
            status, action = ui_text(offer[0]), ui_text(offer[1])
        # Settings lists the plans below each other. The picker already names the provider above.
        self.status.setText(f"{account.provider_name} · {status}" if account.signed_in and not self.compact else status)
        self.button.setText(action)
        # The picker is for choosing. Signing out by accident there would end a running task.
        # Claude Code's sign-in belongs to the user's other work too, so O.R.S.I. never ends it.
        self.button.setVisible(not account.signed_in or not self.compact and account.can_sign_out)
        self.button.setEnabled(not link.busy)
        windows = account.usage.windows if account.signed_in and account.usage is not None else ()
        for index, row in enumerate(self.rows):
            row.setVisible(index < len(windows))
            if index < len(windows):
                row.show_window(windows[index])
        message = link.message or account.error or ""
        self.feedback.setText(ui_text(message) if message else "")
        self.feedback.setVisible(bool(message))
        self.updateGeometry()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if not self.compact:  # The page asks for a height before it knows the width, which cut the last line off.
            self.notice.setMinimumHeight(self.notice.heightForWidth(self.notice.width()))

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self.link.refresh()
