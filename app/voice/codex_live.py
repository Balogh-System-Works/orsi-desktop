"""GPT-Live on a subscription. Codex opens the call, a hidden page carries its sound over WebRTC.

It has the signals and methods of LiveConnection. The tasks, tools and approvals stay with O.R.S.I.:
Codex gets the words of the call, but its own answer to them is stopped before it can do anything.
"""
import base64
import logging
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QFile, QIODevice, QObject, QTimer, QUrl, Signal, Slot

from app.inference.cloud_errors import CloudInferenceError
from app.inference.engine import InferenceUnavailable
from app.security.credential_data import contains_credential
from app.voice.live import PCM_RATE, live_instructions, screen_commentary
from app.voice.models import DEFAULT_SUBSCRIPTION_VOICE, SUBSCRIPTION_VOICES
from app.voice.orchestrator import Delegation, TranscriptDelta, redact

log = logging.getLogger(__name__)

_CONNECT_SECONDS = 25
_LOST = "The voice connection ended. Reconnect to keep talking."
_LIMIT = "Your ChatGPT plan has no voice time left right now. Try again later, or use push-to-talk."
_IDLE = "You are not needed. Reply with exactly: ok"


class _Page(QObject):
    """What the page may call and hear. Nothing else of the app is reachable from it."""
    say = Signal(str)
    answer = Signal(str)
    offer_made = Signal(str)
    sound = Signal(bytes)
    state_changed = Signal(str)

    @Slot(str)
    def offered(self, sdp):
        self.offer_made.emit(sdp)

    @Slot(str)
    def heard(self, part):
        try:
            self.sound.emit(base64.b64decode(part, validate=True))
        except ValueError:
            pass

    @Slot(str)
    def state(self, name):
        self.state_changed.emit(name)


def _open_page(parent):
    """A page without a window, cache or network requests. Only its call reaches the internet."""
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings, QWebEngineUrlRequestInterceptor

    class Offline(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self, info):  # noqa: N802
            info.block(info.requestUrl().scheme() not in ("blob", "data"))

    profile = QWebEngineProfile(parent)
    profile.setUrlRequestInterceptor(Offline(profile))
    page = QWebEnginePage(profile, parent)
    # Chromium runs a hidden page at idle priority. Its sound then waits for the rest of the PC, and the buffers of both
    # sides grow with every wait until the talk lags. Loading hides the page again, so it is shown after that.
    page.loadFinished.connect(lambda _: page.setVisible(True))
    settings = page.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False)
    settings.setAttribute(QWebEngineSettings.WebAttribute.WebRTCPublicInterfacesOnly, True)
    host, channel = _Page(page), QWebChannel(page)
    channel.registerObject("host", host)
    page.setWebChannel(channel)
    script = QFile(":/qtwebchannel/qwebchannel.js")
    if not script.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("The web channel is missing.")
    source = bytes(script.readAll()).decode("utf-8")
    page.setHtml(Path(__file__).with_suffix(".html").read_text(encoding="utf-8").replace("/*QWEBCHANNEL*/", source),
                 QUrl("https://voice.orsi.invalid/"))
    return profile, page, host


class CodexLiveConnection(QObject):
    started = Signal()
    audio_received = Signal(bytes)
    user_text = Signal(object)
    assistant_text = Signal(str)
    assistant_transcript = Signal(object)
    delegated = Signal(object)
    acknowledged = Signal(str)
    failed = Signal(str)
    closed = Signal(object)
    _message = Signal(object)
    _broken = Signal(str)

    def __init__(self, parent=None, *, voice=DEFAULT_SUBSCRIPTION_VOICE, personality=None, language_code="auto", worker_label=None):
        super().__init__(parent)
        if voice not in SUBSCRIPTION_VOICES:
            raise ValueError("Choose an available Live voice.")
        self._voice = voice
        self._instructions = live_instructions(personality=personality, language_code=language_code, worker_label=worker_label)
        self.ready = self._finished = False
        self.metrics = {"input_bytes": 0, "output_bytes": 0}
        self._account = self._profile = self._page = self._host = None
        self._outbox, self._ended_at = SimpleQueue(), {"user": 0, "assistant": 0}
        self._message.connect(self._receive)
        self._broken.connect(self._fail)
        self.timer = QTimer(self, singleShot=True, interval=_CONNECT_SECONDS * 1000)
        self.timer.timeout.connect(lambda: self._fail("The voice call did not connect in time. Reconnect to try again."))

    def open(self, account, model):
        """Start the call. `model` is the worker's, for the thread that Codex needs around a call."""
        from app.security.confidentiality import restricted_local
        if restricted_local():
            self._fail("Live voice is disabled for this Restricted Local launch.")
            return
        if contains_credential(self._instructions, exact_substring=True):
            self._fail("Live voice instructions appear to contain credentials. Choose another personality or remove them.")
            return
        self._account, self._model, self._started_at = account, model, monotonic()
        self._recipient = account.recipient
        try:
            self._profile, self._page, self._host = _open_page(self)
        except (ImportError, OSError, RuntimeError) as error:
            log.warning("The voice page could not start (%s).", type(error).__name__)
            self._fail("Live voice could not start on this PC. Use push-to-talk or chat.")
            return
        self._host.offer_made.connect(self._offered)
        self._host.sound.connect(self._sound)
        self._host.state_changed.connect(self._connection_changed)
        self._page.renderProcessTerminated.connect(lambda *_: self._fail(_LOST))
        self.timer.start()

    def _offered(self, sdp):
        if not self._finished:
            Thread(target=self._run, args=(sdp,), name="orsi-codex-live", daemon=True).start()

    # The rest of the call, beside the window. Everything here speaks to Codex and may wait for it.

    def _run(self, sdp):
        server = thread_id = None
        try:
            server = self._account.ready_server(cancelled=lambda: self._finished)
            if self._account.recipient != self._recipient:
                raise InferenceUnavailable("The ChatGPT account changed. Reconnect Live to continue.")
            thread_id = server.open_thread(model=self._model, baseInstructions=_IDLE)
            events = server.events(thread_id)
            Thread(target=self._listen, args=(server, events, thread_id), name="orsi-codex-live-events", daemon=True).start()
            server.request("thread/realtime/start", {
                "threadId": thread_id, "version": "v3", "outputModality": "audio", "voice": self._voice,
                "transport": {"type": "webrtc", "sdp": sdp}, "prompt": self._instructions, "includeStartupContext": False,
                # O.R.S.I. hears of each request and answers it. Codex must neither confirm nor answer one.
                "clientManagedHandoffs": True, "delegationAckFiller": False}, cancelled=lambda: self._finished)
            while (item := self._outbox.get()) is not None:
                method, text, event_id = item
                server.request(method, {"threadId": thread_id, "text": text,
                                        **({"role": "developer"} if method.endswith("Text") else {})})
                if event_id is not None:
                    self._tell(self.acknowledged, event_id)
        except InferenceUnavailable as error:
            self._tell(self._broken, str(error))
        except Exception as error:
            log.warning("The voice call failed (%s).", type(error).__name__)
            self._tell(self._broken, _LOST)
        finally:
            if thread_id is not None:
                try:
                    server.request("thread/realtime/stop", {"threadId": thread_id}, timeout=5)
                except (CloudInferenceError, InferenceUnavailable):
                    pass
                server.end_thread(thread_id)

    def _listen(self, server, events, thread_id):
        from app.subscription.codex_server import CLOSED, VIOLATION
        while not self._finished:
            try:
                message = events.get(timeout=1)
            except Empty:
                continue
            method, params = message["method"], message.get("params", {})
            if method == "turn/started":
                # Codex starts to answer a spoken request itself. That work is O.R.S.I.'s.
                try:
                    server.request("turn/interrupt", {"threadId": thread_id, "turnId": params["turn"]["id"]}, timeout=10)
                except (CloudInferenceError, InferenceUnavailable, KeyError, TypeError):
                    pass
            elif method in (CLOSED, VIOLATION) or method.startswith("thread/realtime/"):
                self._tell(self._message, message)

    def _tell(self, signal, value):
        try:
            if not self._finished:
                signal.emit(value)
        except RuntimeError:
            pass  # The call was over and deleted in the meantime.

    # The window's thread again.

    @Slot(object)
    def _receive(self, message):
        if self._finished:
            return
        method, params = message["method"], message.get("params", {})
        kind = method.removeprefix("thread/realtime/")
        try:
            if kind == "sdp":
                self._host.answer.emit(params["sdp"])
            elif kind == "transcript/delta":
                self._transcript(params["role"], params["delta"])
            elif kind == "itemAdded" and params["item"].get("type") == "handoff_request":
                identity = params["item"]["handoff_id"]
                if isinstance(identity, str) and 0 < len(identity) <= 512:
                    # The words may still be on their way, and this protocol carries no times.
                    self.delegated.emit(Delegation(identity, self._now() + 600))
            elif kind == "error":
                message = str(params.get("message", "")).casefold()
                self._fail(_LIMIT if any(word in message for word in ("limit", "quota", "429")) else _LOST)
            elif not method.startswith("thread/") or kind == "closed":
                self._fail(_LOST)
        except (AttributeError, KeyError, TypeError, ValueError):
            self._fail("The voice connection sent something unreadable. Reconnect to try again.")

    def _now(self):
        return round((monotonic() - self._started_at) * 1000)

    def _transcript(self, role, text):
        if not isinstance(text, str) or not text:
            return
        end = max(self._now(), self._ended_at.get(role, 0) + 1)
        start = max(self._ended_at.get(role, 0), end - 400)
        self._ended_at[role] = end
        if role == "user":
            self.user_text.emit(TranscriptDelta(text, start, end))
        else:
            text = redact(text[:1000])
            self.assistant_text.emit(text)
            self.assistant_transcript.emit(TranscriptDelta(text, start, end))

    def _connection_changed(self, name):
        if name == "connected" and not self.ready and not self._finished:
            self.ready = True
            self.timer.stop()
            self.metrics["connect_ms"] = self._now()
            self.started.emit()
        elif name in ("failed", "closed") or name.startswith("failed:"):
            log.warning("The voice connection reported %s.", name)
            self._fail(_LOST if self.ready else "The voice call could not connect. Check your network, or use push-to-talk.")

    def _sound(self, pcm):
        if self.ready and pcm and len(pcm) % 2 == 0 and len(pcm) <= PCM_RATE * 2:
            self.metrics.setdefault("first_audio_ms", self._now())
            self.metrics["output_bytes"] += len(pcm)
            self.audio_received.emit(pcm)

    def input_audio(self, pcm):
        if self.ready and pcm:
            self.metrics["input_bytes"] += len(pcm)
            self._host.say.emit(base64.b64encode(pcm).decode("ascii"))

    def protect_commentary(self, text, *, omit_blocked=False):
        return screen_commentary(text, omit_blocked=omit_blocked)

    def update(self, text, delegation_id=None, *, speak=False):
        del delegation_id  # Codex takes updates for the call as a whole. They name their task.
        if not self.ready or not (text := self.protect_commentary(text) if text else ""):
            return None
        event_id = uuid4().hex
        self._outbox.put(("thread/realtime/appendSpeech" if speak else "thread/realtime/appendText", text,
                          event_id if speak else None))
        return event_id

    def stop(self, *, immediate=False):
        del immediate  # Nothing is billed by the minute here, so there is no final count to wait for.
        self._finish()

    @Slot(str)
    def _fail(self, message):
        self._finish(message)

    def _finish(self, error=None):
        if self._finished:
            return
        self._finished, self.ready = True, False
        self.timer.stop()
        self._outbox.put(None)
        page, profile, self._page, self._profile = self._page, self._profile, None, None
        if page is not None:
            page.deleteLater()  # Before its profile, which it uses until the end.
            page.destroyed.connect(profile.deleteLater)
        if error is not None:
            self.failed.emit(error)
        self.closed.emit(dict(self.metrics))
