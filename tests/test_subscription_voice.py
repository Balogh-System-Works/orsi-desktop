"""Live on a subscription: the call goes through Codex, the work stays with O.R.S.I. No sound and no network here."""
import os
from queue import SimpleQueue
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.settings.voice import VoicePreferences, VoiceSettings
from app.state.storage import JsonStore
from app.ui.live_voice import LiveVoiceController
from app.voice import codex_live
from app.voice.codex_live import CodexLiveConnection
from tests.test_subscription_engine import FakeAccount, FakeServer
from app.subscription.codex_engine import CodexInferenceEngine

THREAD = "thread-1"


class Host(QObject):
    say = Signal(str)
    answer = Signal(str)
    offer_made = Signal(str)
    sound = Signal(bytes)
    state_changed = Signal(str)


class VoiceServer(FakeServer):
    def __init__(self):
        super().__init__()
        self.requests = []

    def request(self, method, params=None, *, timeout=30, cancelled=lambda: False):
        self.requests.append((method, params))
        return {}

    def send(self, method, **params):
        self.events(THREAD).put({"method": method, "params": {"threadId": THREAD, **params}})

    def sent(self, method):
        return [params for name, params in self.requests if name == method]


def until(condition):
    for _ in range(300):
        if condition():
            return
        QTest.qWait(10)
    raise AssertionError("Timed out.")


@pytest.fixture
def call(monkeypatch):
    QApplication.instance() or QApplication([])
    host = Host()

    class Page(QObject):
        renderProcessTerminated = Signal()  # noqa: N815
    monkeypatch.setattr(codex_live, "_open_page", lambda parent: (QObject(parent), Page(parent), host))
    server = VoiceServer()
    wire = CodexLiveConnection(voice="ember", language_code="hu", worker_label="Alpha")
    seen = SimpleNamespace(wire=wire, host=host, server=server, failed=[], closed=[], user=[], delegated=[], acknowledged=[],
                           started=[], answers=[], said=[], heard=[])
    wire.failed.connect(seen.failed.append)
    wire.closed.connect(seen.closed.append)
    wire.user_text.connect(seen.user.append)
    wire.delegated.connect(seen.delegated.append)
    wire.acknowledged.connect(seen.acknowledged.append)
    wire.started.connect(lambda: seen.started.append(True))
    wire.audio_received.connect(seen.heard.append)
    host.answer.connect(seen.answers.append)
    host.say.connect(seen.said.append)
    wire.open(FakeAccount(server), "alpha")
    host.offer_made.emit("v=0 offer")
    until(lambda: server.sent("thread/realtime/start"))
    server.send("thread/realtime/sdp", sdp="v=0 answer")
    until(lambda: seen.answers)
    host.state_changed.emit("connected")
    yield seen
    wire.stop(immediate=True)


def test_the_call_starts_with_orsis_instructions_and_leaves_the_work_to_her(call):
    start, = call.server.sent("thread/realtime/start")
    assert call.answers == ["v=0 answer"] and call.started and call.wire.ready
    assert start["voice"] == "ember" and start["transport"] == {"type": "webrtc", "sdp": "v=0 offer"}
    assert start["clientManagedHandoffs"] is True and start["delegationAckFiller"] is False
    assert start["includeStartupContext"] is False
    assert "You are O.R.S.I.'s voice" in start["prompt"] and "Hungarian" in start["prompt"] and "Alpha" in start["prompt"]
    assert "dynamicTools" not in call.server.threads[0]


def test_codex_never_answers_a_spoken_request_itself(call):
    call.server.send("turn/started", turn={"id": "turn-9"})
    until(lambda: call.server.sent("turn/interrupt"))
    assert call.server.sent("turn/interrupt") == [{"threadId": THREAD, "turnId": "turn-9"}]


def test_sound_goes_both_ways_only_while_connected(call):
    call.wire.input_audio(b"\1\0" * 480)
    assert call.said
    call.host.sound.emit(b"\2\0" * 960)
    assert call.heard == [b"\2\0" * 960]
    call.wire.stop()
    call.wire.input_audio(b"\1\0" * 480)
    call.host.sound.emit(b"\2\0" * 960)
    assert len(call.said) == len(call.heard) == 1


def test_updates_are_screened_and_only_spoken_ones_are_confirmed(call):
    silent = call.wire.update("Task 1 · Working.", "item_1")
    spoken = call.wire.update("The file has 3 lines.", "item_1", speak=True)
    until(lambda: call.acknowledged)
    assert silent and call.acknowledged == [spoken]
    assert call.server.sent("thread/realtime/appendText") == [{"threadId": THREAD, "text": "Task 1 · Working.", "role": "developer"}]
    assert call.server.sent("thread/realtime/appendSpeech") == [{"threadId": THREAD, "text": "The file has 3 lines."}]
    assert call.wire.update("", "item_1") is None
    secret = "sk-proj-" + "a1B2c3D4" * 6
    call.wire.update("The key is " + secret, speak=True)
    until(lambda: len(call.acknowledged) == 2)
    assert secret not in str(call.server.requests)


@pytest.mark.parametrize("method, params, words", [
    ("thread/realtime/error", {"message": "usage limit reached"}, "voice time"),
    ("thread/realtime/error", {"message": "private detail"}, "ended"),
    ("thread/realtime/closed", {"reason": "error"}, "ended"),
    ("connection/closed", {}, "ended"),
    ("thread/realtime/transcript/delta", {}, "unreadable"),
])
def test_a_lost_call_is_explained_once_without_the_providers_words(call, method, params, words):
    from app.subscription.codex_server import CLOSED
    call.server.send(CLOSED if method == "connection/closed" else method, **params)
    until(lambda: call.closed)
    assert len(call.failed) == len(call.closed) == 1 and words in call.failed[0] and "private" not in call.failed[0]
    until(lambda: call.server.ended)  # Codex keeps nothing of the call.
    assert call.server.sent("thread/realtime/stop")


def test_a_restricted_launch_opens_nothing(monkeypatch):
    monkeypatch.setenv("ORSI_RESTRICTED_LOCAL", "1")
    monkeypatch.setattr(codex_live, "_open_page", lambda parent: pytest.fail("opened a page"))
    wire, failed = CodexLiveConnection(), []
    wire.failed.connect(failed.append)
    wire.open(FakeAccount(VoiceServer()), "alpha")
    assert failed and "Restricted Local" in failed[0]


def test_a_spoken_request_becomes_one_task_for_orsis_own_worker(monkeypatch):
    """The whole way through the controller, with the messages of a real call."""
    QApplication.instance() or QApplication([])
    host = Host()
    monkeypatch.setattr(codex_live, "_open_page", lambda parent: (QObject(parent), type(
        "Page", (QObject,), {"renderProcessTerminated": Signal()})(parent), host))
    server = VoiceServer()
    engine = CodexInferenceEngine(FakeAccount(server), owns_account=True)

    class Device(QObject):
        audio, failed = Signal(bytes), Signal(str)
        format, speech_pending, output_level = (24000, 1, "<i2"), False, 0.0
        start = stop = interrupt = play = lambda self, *args, **options: None
    live = LiveVoiceController()
    live.use_audio(Device(), Device())
    live.start(engine, VoicePreferences(model="gpt-live-1.2"))
    try:
        host.offer_made.emit("offer")
        until(lambda: server.sent("thread/realtime/start"))
        assert server.sent("thread/realtime/start")[0]["voice"] == "cove"
        host.state_changed.emit("connected")
        assert live.connected
        for part in (" Please", " search the web", " for the tallest", " building in Oslo."):
            server.send("thread/realtime/transcript/delta", role="user", delta=part)
        server.send("thread/realtime/itemAdded", item={"type": "handoff_request", "handoff_id": "item_1",
                                                       "input_transcript": "changed by the model"})
        until(lambda: live.tasks.pending())
        task, = live.tasks.pending()
        assert task.request == "Please search the web for the tallest building in Oslo."  # The user's words, not the model's.
        QTest.qWait(400)
        assert len(live.tasks.pending()) == 1
    finally:
        live.stop(immediate=True)
        engine.close()


def test_the_subscription_voice_is_its_own_setting_and_old_files_still_load(tmp_path):
    settings = VoiceSettings(JsonStore(tmp_path / "voice.json"))
    settings.select(live_voice="marin", subscription_voice="maple")
    assert VoiceSettings(JsonStore(tmp_path / "voice.json")).current.subscription_voice == "maple"
    settings.select(subscription_voice="cove")
    assert "subscription_voice" not in (tmp_path / "voice.json").read_text()  # So an older version can read it too.
    with pytest.raises(ValueError):
        settings.select(subscription_voice="marin")


def test_another_account_never_gets_the_call(monkeypatch):
    QApplication.instance() or QApplication([])
    host, server, failed = Host(), VoiceServer(), []
    monkeypatch.setattr(codex_live, "_open_page", lambda parent: (QObject(parent), type(
        "Page", (QObject,), {"renderProcessTerminated": Signal()})(parent), host))
    account = FakeAccount(server)
    wire = CodexLiveConnection()
    wire.failed.connect(failed.append)
    wire.open(account, "alpha")
    account.recipient = "subscription:" + "f" * 64  # Someone else signed in while the call was being prepared.
    host.offer_made.emit("offer")
    until(lambda: failed)
    assert "account changed" in failed[0] and not server.threads and not server.requests


def test_a_request_of_codex_itself_ends_the_call(call):
    from app.subscription.codex_server import VIOLATION
    call.server.send(VIOLATION)
    until(lambda: call.closed)
    assert len(call.failed) == 1
