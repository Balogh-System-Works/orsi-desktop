"""The Claude account behind Subscription mode: whether Claude Code is signed in, its models and its usage."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
import logging
import re
from subprocess import TimeoutExpired
from threading import Event, RLock, Thread
from time import monotonic

from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.runtime.owned_process import start_owned_process
from app.settings.model_capabilities import EFFORTS
from app.state.storage import JsonStore
from app.subscription.claude_process import ClaudeProcess, environment, find_claude, sweep, unavailable
from app.subscription.codex_account import SubscriptionModel, Usage, UsageWindow, _SavedState, _SLUG

log = logging.getLogger(__name__)
SIGNED_OUT = "Sign in to Claude Code first. Open the model list below, or Settings > Models."
NO_PLAN = "Claude Code is not signed in with a Claude plan. Sign in with your plan to use it here."
_WINDOW = 200_000  # Until Claude Code reports the real one with its first reply.
_REPLY_TOKENS = 32_000
_LOGIN_SECONDS = 600
_WINDOWS = (("five_hour", 300), ("seven_day", 10_080))


def read_usage(limits):
    """Both ways that Claude Code reports usage: as a percentage on request, as a share with a reply."""
    windows, reached = [], False
    for key, minutes in _WINDOWS:
        window = limits.get(key) if isinstance(limits, dict) else None
        used = window.get("utilization") if isinstance(window, dict) else None
        if type(used) not in {int, float}:
            continue
        resets = window.get("resets_at", window.get("resetsAt"))
        if "resetsAt" in window:
            used *= 100
        elif isinstance(resets, str):
            try:
                resets = int(datetime.fromisoformat(resets).timestamp())
            except ValueError:
                resets = None
        reached = reached or used >= 100
        windows.append(UsageWindow(minutes, max(0, min(100, round(used))), resets if type(resets) is int else None))
    return Usage(tuple(windows), reached)


def read_models(entries, known=()):
    """The models that Claude Code offers for this plan, under the names that it follows to newer versions."""
    limits = {model.id: model.max_input_tokens for model in known}
    models, default, resolved = [], None, {}
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("value"), str):
            continue
        slug, target = entry["value"], entry.get("resolvedModel")
        if slug == "default":
            default = target
            continue
        offered = entry.get("supportedEffortLevels") if entry.get("supportsEffort") else ("medium",)
        efforts = tuple(effort for effort in EFFORTS if effort in (offered or ()))
        if _SLUG.fullmatch(slug) is None or not efforts:
            continue
        version = str(entry.get("description") or "").partition(" · ")[0]
        name = version if version.startswith(str(entry.get("displayName") or slug)) else entry.get("displayName") or slug
        resolved.setdefault(target, slug)
        models.append(SubscriptionModel(id=slug, name=str(name)[:80], provider="claude",
            max_input_tokens=limits.get(slug, _WINDOW), max_output_tokens=_REPLY_TOKENS,
            supported_reasoning_efforts=efforts, reasoning_effort="high" if "high" in efforts else efforts[0]))
    return tuple(models), resolved.get(default) or (models[0].id if models else None)


class ClaudeAccount:
    """Shared by every thread of a profile. The sign-in belongs to Claude Code and also serves the user's own sessions."""
    provider_name = "Claude"
    can_sign_out = False  # It would sign the user out of Claude Code as well.
    finds_sign_in = True
    placeholder = SubscriptionModel(id="claude", name="Claude", max_input_tokens=_WINDOW, max_output_tokens=_REPLY_TOKENS,
        supported_reasoning_efforts=("medium",), reasoning_effort="medium", provider="claude")

    def __init__(self, home, *, start=ClaudeProcess.start):
        self.home, self.start = home, start
        self._store = JsonStore(home / "account_v1.json")
        self._lock = RLock()
        self._closed = Event()
        self._observers = []
        self._refreshing = False
        self._login = None
        self._swept = False
        self.revision = 0
        self.usage = self.error = None
        try:
            self._saved = _SavedState.model_validate_json(json.dumps(self._store.load(default={})))
        except (OSError, ValueError):
            log.warning("The saved Claude details could not be read.")
            self._saved = _SavedState()

    signed_in = property(lambda self: self._saved.recipient is not None)
    signing_in = property(lambda self: self._login is not None)
    plan = property(lambda self: self._saved.plan)
    models = property(lambda self: self._saved.models)
    default_model = property(lambda self: self._saved.default_model)

    @property
    def recipient(self):
        """A stable name for this account at this provider, without its address."""
        return "claude:" + (self._saved.recipient or sha256(b"claude:signed-out").hexdigest())

    def observe(self, observer):
        with self._lock:
            self._observers.append(observer)

        def stop():
            with self._lock:
                if observer in self._observers:
                    self._observers.remove(observer)
        return stop

    def _changed(self):
        for observer in tuple(self._observers):
            try:
                observer()
            except Exception:
                log.warning("A subscription observer failed.")

    def _remember(self, state):
        with self._lock:
            previous, self._saved = self._saved, state
            if previous.recipient != state.recipient:
                self.revision += 1
                self.usage = None
        if previous != state:
            try:
                self.home.mkdir(parents=True, exist_ok=True)
                self._store.save(state.model_dump(mode="json"))
            except OSError:
                log.warning("The Claude details could not be saved.")
            self._changed()

    # Claude Code -----------------------------------------------------------------------------------

    def open(self, *, cancelled=lambda: False, **options):
        """Start a conversation, and make sure that it runs on the plan and on the account that was chosen."""
        from app.security.confidentiality import restricted_local
        if restricted_local():
            raise CloudInferenceError("Subscriptions are disabled for this Restricted Local launch.",
                                      code=CloudErrorCode.PERMISSION)
        if self._closed.is_set():
            raise CloudInferenceError("The subscription connection is closed.", code=CloudErrorCode.CLOSED)
        if not self._swept:
            self._swept = True
            sweep(self.home)
        session = self.start(self.home, cancelled=lambda: cancelled() or self._closed.is_set(), **options)
        try:
            self._read(session.hello)
        except BaseException:
            session.close()
            raise
        return session

    def _read(self, hello):
        account = hello.get("account") if isinstance(hello.get("account"), dict) else {}
        plan = account.get("subscriptionType")
        identity = [hello.get("stored_login_organization_uuid"), account.get("email")]
        # An API key or another cloud would be billed by use, not by the plan.
        if account.get("apiProvider") != "firstParty" or not isinstance(plan, str) or not plan or not any(identity):
            self._remember(self._saved.model_copy(update={"recipient": None, "plan": None}))
            return
        models, default = read_models(hello.get("models"), self._saved.models)
        self._remember(_SavedState(
            recipient=sha256(json.dumps(["claude", *identity]).encode("utf-8")).hexdigest(),
            plan=re.sub(r"^claude ", "", plan, flags=re.IGNORECASE)[:40],
            models=models or self._saved.models, default_model=default or self._saved.default_model))

    def note_usage(self, info):
        """Usage that Claude Code sends along with a reply."""
        update = read_usage(info.get("unifiedWindows") if isinstance(info, dict) else None)
        if update.windows:
            self.usage = update
            self._changed()

    def note_window(self, model_id, window):
        """The context size of a model, which Claude Code only tells after a reply."""
        if type(window) is not int or not 1024 + _REPLY_TOKENS <= window <= 10_000_000:
            return
        models = tuple(model.model_copy(update={"max_input_tokens": window - _REPLY_TOKENS})
                       if model.id == model_id else model for model in self._saved.models)
        self._remember(self._saved.model_copy(update={"models": models}))

    def refresh(self, *, account=False):
        """Update account and usage in the background. Reading them sends no message."""
        with self._lock:
            if self._refreshing or self._closed.is_set():
                return
            self._refreshing = True

        def work():
            try:
                self._refresh()
            finally:
                self._refreshing = False
        Thread(target=work, name="orsi-claude-account", daemon=True).start()

    def _refresh(self):
        session = None
        try:
            session = self.open()
            if self.signed_in:
                reply = session.request({"subtype": "get_usage"})
                update = read_usage(reply.get("rate_limits"))
                if update.windows:
                    self.usage = update
            self.error = None
        except CloudInferenceError as error:
            self.error = str(error)
        except Exception as error:
            log.warning("The Claude account could not be read (%s).", type(error).__name__)
            self.error = "Your subscription could not be read. Try again."
        finally:
            if session is not None:
                session.close()
        self._changed()

    # Sign-in ---------------------------------------------------------------------------------------

    def sign_in(self):
        """Run Claude Code's own sign-in. It opens Anthropic's page and keeps the result to itself."""
        executable = find_claude()
        self.cancel_sign_in()
        self.home.mkdir(parents=True, exist_ok=True)
        try:
            process = start_owned_process([str(executable), "auth", "login", "--claudeai"], cwd=self.home, env=environment())
        except OSError:
            raise unavailable("Claude Code could not start. Try again.") from None
        with self._lock:
            self._login, self.error = process, None
        self._changed()
        Thread(target=self._wait_for_login, args=(process,), name="orsi-claude-login", daemon=True).start()

    def _wait_for_login(self, process):
        deadline, finished = monotonic() + _LOGIN_SECONDS, False
        while self._login is process and not self._closed.is_set() and monotonic() < deadline:
            try:
                finished = process.wait(timeout=0.2) == 0
                break
            except TimeoutExpired:
                continue
        process.close()
        with self._lock:
            if self._login is not process:
                return  # It was cancelled.
            self._login = None
        if finished:
            self._refresh()
        if not self.signed_in and self.error is None:
            self.error = NO_PLAN if finished else "The Claude sign-in did not finish. Try again."
        self._changed()

    def cancel_sign_in(self):
        with self._lock:
            process, self._login = self._login, None
        if process is not None:
            self._changed()  # The thread that waits for it also closes it.

    def close(self):
        self._closed.set()
        with self._lock:
            self._login = None
            self._observers.clear()
