"""The ChatGPT account behind Subscription mode: sign-in, models and what is left of the plan."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import re
from threading import Event, RLock, Thread

from pydantic import BaseModel, ConfigDict, Field

from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.settings.model_capabilities import CHAT_CONTRACTS, EFFORTS
from app.state.storage import JsonStore
from app.subscription.codex_server import CLOSED, CodexServer

log = logging.getLogger(__name__)
SIGNED_OUT = "Sign in with ChatGPT in Settings to use your subscription."
CHANGED = "The ChatGPT account changed. Start a new chat for this account."
_SLUG = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,127}$")
_DEFAULT_WINDOW = 272_000
_REPLY_TOKENS = 128_000
_LOGIN_HOSTS = ("https://auth.openai.com/", "https://chatgpt.com/")


class SubscriptionModel(BaseModel):
    """One model of the plan, with the limits that O.R.S.I. works within."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    id: str = Field(pattern=_SLUG.pattern)
    name: str = Field(min_length=1, max_length=80)
    max_input_tokens: int = Field(ge=1024, le=10_000_000)
    max_output_tokens: int = Field(ge=32, le=10_000_000)
    supported_reasoning_efforts: tuple[str, ...] = Field(min_length=1)
    reasoning_effort: str
    images: bool = True
    audio: bool = False
    provider: str = "codex"
    qualified: bool = False
    temperature: None = None

    @property
    def context_length(self):
        return self.max_input_tokens + self.max_output_tokens

    effective_context_length = context_length


class _SavedState(BaseModel):
    """What the app knows before Codex runs. It holds no name, address or key."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    recipient: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    plan: str | None = Field(default=None, max_length=40)
    models: tuple[SubscriptionModel, ...] = ()
    default_model: str | None = None


@dataclass(frozen=True)
class UsageWindow:
    minutes: int | None
    used_percent: int
    resets_at: int | None


@dataclass(frozen=True)
class Usage:
    windows: tuple[UsageWindow, ...] = ()
    reached: bool = False


def read_usage(snapshot):
    windows = []
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict) or type(window.get("usedPercent")) not in {int, float}:
            continue
        minutes, resets = window.get("windowDurationMins"), window.get("resetsAt")
        windows.append(UsageWindow(minutes if type(minutes) is int else None,
                                   max(0, min(100, round(window["usedPercent"]))),
                                   resets if type(resets) is int else None))
    return Usage(tuple(windows), bool(snapshot.get("rateLimitReachedType")))


def read_models(entries, limits):
    """Offer the listed models with the reasoning levels that O.R.S.I. can control herself."""
    models, default = [], None
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("hidden"):
            continue
        slug = entry.get("model")
        offered = [level.get("reasoningEffort") for level in entry.get("supportedReasoningEfforts") or ()
                   if isinstance(level, dict)]
        efforts = tuple(effort for effort in EFFORTS if effort in offered)
        if not isinstance(slug, str) or _SLUG.fullmatch(slug) is None or not efforts:
            continue
        contract = CHAT_CONTRACTS.get(slug)
        effort = entry.get("defaultReasoningEffort")
        name = contract.name if contract is not None else re.sub(r"(?<=\d)-(?=[A-Z])", " ", str(entry.get("displayName") or slug))
        models.append(SubscriptionModel(
            id=slug, name=name[:80],
            # Codex itself keeps 5% free for its own overhead.
            max_input_tokens=max(1024, limits.get(slug, _DEFAULT_WINDOW) * 95 // 100),
            max_output_tokens=contract.output if contract is not None else _REPLY_TOKENS,
            supported_reasoning_efforts=efforts, reasoning_effort=effort if effort in efforts else efforts[0],
            images="image" in (entry.get("inputModalities") or ()),
            audio="audio" in (entry.get("inputModalities") or ())))
        if entry.get("isDefault"):
            default = slug
    return tuple(models), default or (models[0].id if models else None)


class CodexAccount:
    """Shared by every thread of a profile. Nothing starts until the mode is used or its settings are opened."""
    provider_name = "ChatGPT"
    can_sign_out = True
    finds_sign_in = False

    def __init__(self, home, *, start=CodexServer.start):
        self.home = home
        self._start = start
        self._store = JsonStore(home / "account_v1.json")
        self._lock, self._start_lock = RLock(), RLock()
        self._server = None
        self._closed = Event()
        self._observers = []
        self._refreshing = False
        self._login = None
        self.revision = 0
        self.usage = None
        self.error = None
        try:
            self._saved = _SavedState.model_validate_json(json.dumps(self._store.load(default={})))
        except (OSError, ValueError):
            log.warning("The saved subscription details could not be read.")
            self._saved = _SavedState()

    # What the interface shows -------------------------------------------------

    @property
    def signed_in(self):
        return self._saved.recipient is not None

    @property
    def signing_in(self):
        return self._login is not None

    @property
    def plan(self):
        return self._saved.plan

    @property
    def models(self):
        return self._saved.models

    @property
    def default_model(self):
        return self._saved.default_model

    @property
    def recipient(self):
        """A stable name for this account at this provider, without its address."""
        return "subscription:" + (self._saved.recipient or sha256(b"codex:signed-out").hexdigest())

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

    # Connection ----------------------------------------------------------------

    def server(self, *, cancelled=lambda: False):
        """The running Codex program, started when it is first needed."""
        from app.security.confidentiality import restricted_local
        if restricted_local():
            raise CloudInferenceError("Subscriptions are disabled for this Restricted Local launch.",
                                      code=CloudErrorCode.PERMISSION)
        with self._start_lock:
            if self._closed.is_set():
                raise CloudInferenceError("The subscription connection is closed.", code=CloudErrorCode.CLOSED)
            if self._server is not None and self._server.alive:
                return self._server
            server = self._start(self.home, cancelled=lambda: cancelled() or self._closed.is_set())
            try:
                server.listen(self._account_event)
                self._read_account(server)
            except BaseException:
                server.close()
                raise
            self._server = server
            return server

    def ready_server(self, *, cancelled=lambda: False):
        server = self.server(cancelled=cancelled)
        if not self.signed_in:
            raise CloudInferenceError(SIGNED_OUT, code=CloudErrorCode.AUTHENTICATION)
        return server

    def _read_account(self, server):
        reply = server.request("account/read", {"refreshToken": False})
        account, routing = reply.get("account"), reply.get("workspaceRouting")
        recipient = plan = None
        # Any other kind of sign-in would be billed by use, not by the subscription.
        if isinstance(account, dict) and account.get("type") == "chatgpt":
            routing = routing if isinstance(routing, dict) else {}
            identity = [routing.get("chatgptAccountId"), reply.get("userId") or account.get("email")]
            if not any(identity):
                raise CloudInferenceError("Codex did not say which ChatGPT account is signed in. Sign in again.",
                                          code=CloudErrorCode.AUTHENTICATION)
            recipient = sha256(json.dumps(["codex", *identity]).encode("utf-8")).hexdigest()
            plan = account.get("planType") if isinstance(account.get("planType"), str) else None
        models, default = self._saved.models, self._saved.default_model
        if recipient is not None:
            entries = server.request("model/list", {"limit": 100}).get("data")
            found, chosen = read_models(entries if isinstance(entries, list) else (), server.limits)
            if found:
                models, default = found, chosen
        self._remember(_SavedState(recipient=recipient, plan=plan[:40] if plan else None, models=models,
                                   default_model=default))
        if recipient is not None:
            self._read_usage(server)

    def _remember(self, state):
        with self._lock:
            previous, self._saved = self._saved, state
            if previous.recipient != state.recipient:
                self.revision += 1
                self.usage = None
        if previous != state:
            try:
                self._store.save(state.model_dump(mode="json"))
            except OSError:
                log.warning("The subscription details could not be saved.")
        self._changed()

    def _read_usage(self, server):
        try:
            reply = server.request("account/rateLimits/read")
        except CloudInferenceError:
            return  # Usage is only information. The plan itself decides whether a request is accepted.
        snapshot = reply.get("rateLimits")
        if isinstance(snapshot, dict):
            self.usage = read_usage(snapshot)
            self._changed()

    def _account_event(self, method, params):
        if method == "account/rateLimits/updated":
            snapshot = params.get("rateLimits")
            # Other limits, such as one for a single model, are reported under their own names.
            if isinstance(snapshot, dict) and snapshot.get("limitId") in {None, "codex"}:
                update = read_usage(snapshot)
                if update.windows:
                    self.usage = update
                    self._changed()
        elif method == "account/login/completed":
            self._login_finished(params)
        elif method == "account/updated" and not self.signing_in:
            self.refresh(account=True)
        elif method == CLOSED:
            if self._login is not None:
                self._login = None
            self._changed()

    def refresh(self, *, account=False):
        """Update account and usage in the background."""
        with self._lock:
            if self._refreshing or self._closed.is_set():
                return
            self._refreshing = True

        def work():
            try:
                self._refresh(account)
            finally:
                self._refreshing = False
        Thread(target=work, name="orsi-subscription", daemon=True).start()

    def _refresh(self, account):
        try:
            running = self._server is not None and self._server.alive
            server = self.server()
            if account and running:
                self._read_account(server)
            elif running and self.signed_in:
                self._read_usage(server)
            self.error = None
        except CloudInferenceError as error:
            self.error = str(error)
        except Exception as error:
            log.warning("The subscription could not be read (%s).", type(error).__name__)
            self.error = "Your subscription could not be read. Try again."
        self._changed()

    # Sign-in ---------------------------------------------------------------------

    def sign_in(self):
        """Begin OpenAI's own sign-in and return the page to open. Codex receives and keeps the result."""
        server = self.server()
        self.cancel_sign_in()
        reply = server.request("account/login/start", {"type": "chatgpt"})
        url, identity = reply.get("authUrl"), reply.get("loginId")
        if not isinstance(url, str) or not url.startswith(_LOGIN_HOSTS) or not isinstance(identity, str):
            raise CloudInferenceError("Codex could not start the sign-in. Try again.", code=CloudErrorCode.AUTHENTICATION)
        self._login, self.error = identity, None
        self._changed()
        return url

    def cancel_sign_in(self):
        identity, self._login = self._login, None
        server = self._server
        if identity is not None and server is not None and server.alive:
            try:
                server.request("account/login/cancel", {"loginId": identity})
            except CloudInferenceError:
                pass  # It had already ended.
            self._changed()

    def _login_finished(self, params):
        if self._login is None or params.get("loginId") not in {None, self._login}:
            return
        self._login = None
        if params.get("success") is True:
            self._restart()
        else:
            self.error = "The ChatGPT sign-in did not finish. Try again."
            self._changed()

    def _restart(self):
        """The model list depends on the account, and Codex reads it only when it starts."""
        def work():
            with self._start_lock:
                server, self._server = self._server, None
                if server is not None:
                    server.close()
            self._refresh(False)
        Thread(target=work, name="orsi-subscription-restart", daemon=True).start()

    def sign_out(self):
        self.cancel_sign_in()
        server = self.server()
        server.request("account/logout")
        self._remember(self._saved.model_copy(update={"recipient": None, "plan": None}))

    def close(self):
        self._closed.set()
        with self._start_lock:
            server, self._server = self._server, None
        if server is not None:
            server.close()
        with self._lock:
            self._observers.clear()


class SubscriptionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    provider: str = "codex"
    model: str | None = None
    efforts: dict[str, str] = Field(default_factory=dict)


class SubscriptionCatalog:
    """The chosen model and reasoning levels. Same use as the Cloud model catalog."""

    selection_notice = None

    def __init__(self, account, store=None):
        self.account, self._store = account, store
        self._selection = SubscriptionSelection()
        if store is not None:
            try:
                self._selection = SubscriptionSelection.model_validate_json(json.dumps(store.load(default={})))
            except (OSError, ValueError):
                log.warning("The saved subscription model could not be read.")

    def reopened(self):
        return SubscriptionCatalog(self.account, self._store)

    @property
    def choices(self):
        return self.current_id, dict(self._selection.efforts)

    @property
    def profiles(self):
        return self.account.models

    @property
    def current_id(self):
        known = {model.id for model in self.account.models}
        chosen = self._selection.model
        return chosen if chosen in known else self.account.default_model

    def _profile(self, model_id):
        for model in self.account.models:
            if model.id == model_id:
                return model
        return None

    @property
    def current_profile(self):
        model = self._profile(self.current_id)
        if model is None:
            # Before the first sign-in there is no list yet.
            model = getattr(self.account, "placeholder", None) or SubscriptionModel(
                id="codex", name="Codex", max_input_tokens=_DEFAULT_WINDOW * 95 // 100,
                max_output_tokens=_REPLY_TOKENS, supported_reasoning_efforts=("medium",), reasoning_effort="medium")
        effort = self._selection.efforts.get(model.id)
        return model.model_copy(update={"reasoning_effort": effort}) if effort in model.supported_reasoning_efforts else model

    def _save(self, selection):
        if self._store is not None:
            self._store.save(selection.model_dump(mode="json"))
        self._selection = selection

    def select(self, model_id):
        if self._profile(model_id) is None:
            raise ValueError("This model is not part of the subscription.")
        self._save(self._selection.model_copy(update={"model": model_id}))

    def select_reasoning_effort(self, effort):
        profile = self.current_profile
        if effort not in profile.supported_reasoning_efforts:
            raise ValueError("This reasoning level is not available for the model.")
        self._save(self._selection.model_copy(update={"efforts": {**self._selection.efforts, profile.id: effort}}))
