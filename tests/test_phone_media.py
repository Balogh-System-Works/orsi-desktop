"""Files, dictation and Live from the phone page. Synthetic files, sound and providers only."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import socket
from types import SimpleNamespace
from urllib.parse import quote
import wave

import httpx
import openai.resources.audio  # noqa: F401  Slow to load, so not during the first request.
import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

import app.session.host as session_host
import app.session.voice as session_voice
from app.ui import live_voice
from tests.test_live_voice import FakeMic, FakeSpeaker, FakeWire, delegate
from tests.test_message_images import image_bytes
from tests.test_phone_interface import Provider, begin, finished, snapshot, studio, thread
from tests.test_web_access import Browser, port, served  # noqa: F401
from tests.test_workstation import until

PICTURE = image_bytes("#6272ac", 640, 480)


def upload(browser, content, name, *, thread_id=None, **headers):
    return browser.ask("POST", "/api/files" + (f"?thread_id={thread_id}" if thread_id else ""), content,
                       {"Content-Type": "application/octet-stream", "X-File-Name": quote(name), **headers})


def drafts(owner):
    """Every stored file that no saved message owns."""
    stores = [view.service.store.attachment_store for view in owner.threads.views]
    return list({reference.id: reference for store in stores for reference in store._drafts.values()}.values())


def recording(seconds=1.0, *, loud=True, rate=16000, channels=1):
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((b"\x00\x20\x00\xe0" if loud else bytes(4)) * int(rate * seconds / 2))
    return output.getvalue()


# Files.

def test_files_reach_the_model_and_the_thread(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        requests, handle = [], provider.handle

        async def watch(request):
            requests.append(request.content.decode("utf-8", "replace"))
            return await handle(request)
        monkeypatch.setattr(provider, "handle", watch)
        owner.window.input.setPlainText("My own draft")
        status, photo = upload(browser, PICTURE, "Tó.png")
        assert status == 200 and photo["name"] == "Tó.png" and photo["kind"] == "image"
        status, notes = upload(browser, b"The code word is heliotrope.", "..\\notes?.txt")
        assert status == 200 and notes["name"] == "_notes_.txt" and notes["kind"] == "file"
        assert len(drafts(owner)) == 2

        started = begin(browser, "What is this?", files=[photo["file_id"], notes["file_id"]])
        question, answer = finished(browser, started["thread_id"])
        assert question["content"] == "What is this?" and answer["content"] == "Done"
        assert [image["name"] for image in question["images"]] == ["Tó.png"] and question["files"] == ["_notes_.txt"]
        sent = next(text for text in requests if "What is this?" in text and '"input_image"' in text)
        assert "heliotrope" in sent or "input_file" in sent
        until(lambda: not drafts(owner), 5)  # Nothing is left of the uploads.
        assert owner.window.input.toPlainText() == "My own draft" and not owner.window.attachment_tray.count
        path = f"/api/threads/{started['thread_id']}/pictures/{question['images'][0]['id']}?full=1"
        assert browser.ask("GET", path)[1] == PICTURE

        # Without words, into the same thread. A repeated request does not send it again.
        status, second = upload(browser, PICTURE, "again.png", thread_id=started["thread_id"])
        values = {"text": "", "files": [second["file_id"]], "request_id": "only-a-picture", "thread_id": started["thread_id"],
                  "generation": snapshot(browser)["generation"]}
        status, result = browser.ask("POST", "/api/messages", values)
        assert status == 200, result
        finished(browser, started["thread_id"])
        assert browser.ask("POST", "/api/messages", values) == (200, result | {"repeated": True})
        assert len(finished(browser, started["thread_id"])) == 4


def test_a_refused_message_keeps_its_files_for_another_try(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        key = begin(browser, "Draw a blue circle")["thread_id"]
        until(lambda: provider.asked, 20)
        _, photo = upload(browser, PICTURE, "photo.png")
        values = {"text": "And this?", "files": [photo["file_id"]], "request_id": "photo-request",
                  "generation": snapshot(browser)["generation"], "thread_id": key}
        assert browser.ask("POST", "/api/messages", values)[0] == 409
        assert [reference.id for reference in drafts(owner)] == [photo["file_id"]]
        provider.gate.set()
        finished(browser, key)
        assert browser.ask("POST", "/api/messages", values)[0] == 200
        assert finished(browser, key)[-2]["images"]
        until(lambda: not drafts(owner), 5)
        # Refused after the files were copied into the thread: the copies go, the upload stays.
        _, second = upload(browser, PICTURE, "second.png")
        values |= {"files": [second["file_id"]], "request_id": "second-request"}
        with monkeypatch.context() as patch:
            patch.setattr(type(owner.window), "submit", lambda *_, **__: None)
            assert browser.ask("POST", "/api/messages", values)[0] == 409
        assert [reference.id for reference in drafts(owner)] == [second["file_id"]]
        browser.ask("POST", f"/api/files/{second['file_id']}/drop", {})
        values["files"] = [photo["file_id"]]
        # It was used, so a new message can't name it.
        values |= {"request_id": "another-request"}
        assert browser.ask("POST", "/api/messages", values)[0] == 404
        assert drafts(owner) == [] and len(finished(browser, key)) == 4


def test_uploads_are_checked_bounded_and_removable(tmp_path, port, monkeypatch):
    monkeypatch.setattr(session_host, "MAX_UPLOAD", 5000)
    monkeypatch.setattr(session_host, "_MAX_UPLOADS", 3)
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        assert upload(Browser(port), b"text", "a.txt")[0] == 401
        assert upload(browser, b"text", "a.txt", Origin="https://elsewhere.example")[0] == 403
        assert upload(browser, b"text", "a.txt", **{"Content-Type": "text/plain"})[0] == 400
        assert upload(browser, b"x" * 5001, "a.txt")[0] == 400
        assert upload(browser, b"", "a.txt")[0] == 400
        status, result = upload(browser, b"not a picture", "a.png")
        assert status == 400 and result["message"] and not drafts(owner)

        kept = [upload(browser, b"text %d" % number, "a.txt")[1]["file_id"] for number in range(4)]
        assert sorted(reference.id for reference in drafts(owner)) == sorted(kept[1:])
        assert browser.ask("POST", f"/api/files/{kept[1]}/drop", {})[0] == 200
        assert browser.ask("POST", f"/api/files/{kept[1]}/drop", {})[0] == 200
        assert sorted(reference.id for reference in drafts(owner)) == sorted(kept[2:])
        store = owner.window.service.store.attachment_store
    assert not store._drafts  # Locking or closing removes what was never sent.


def test_text_that_only_looks_like_files_is_refused(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        generation = snapshot(browser)["generation"]
        for files, status in (("att-1", 400), ([1], 400), ([], 400), (["att-" + "0" * 32], 404)):
            asked = {"text": "", "files": files, "request_id": "strange-files", "generation": generation}
            assert browser.ask("POST", "/api/messages", asked)[0] == status
        assert len(owner.threads.views) == 1


def test_messages_are_read_again_when_the_desktop_unloads_their_thread_meanwhile(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        key = begin(browser, "Plan my garden")["thread_id"]
        finished(browser, key)
        live = owner.threads._live
        unloaded = SimpleNamespace(service=SimpleNamespace(store=object()))
        answers = [{key: unloaded}]
        monkeypatch.setattr(owner.threads, "_live", lambda: answers.pop() if answers else live())
        page = in_background(lambda: owner.threads.session.history(key))
        assert page["messages"][0]["content"] == "Plan my garden" and not answers


# Dictation.

def test_dictation_returns_text_even_while_an_answer_is_made(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        heard, handle = [], provider.handle

        async def transcribing(request):
            if request.url.path.endswith("/audio/transcriptions"):
                heard.append(request.content)
                return httpx.Response(200, json={"text": " Plan my garden. "})
            return await handle(request)
        monkeypatch.setattr(provider, "handle", transcribing)

        def dictate(content, path="/api/transcriptions", **headers):
            return browser.ask("POST", path, content, {"Content-Type": "audio/wav", **headers})
        assert dictate(recording()) == (200, {"text": "Plan my garden."})
        assert b"gpt-transcribe" in heard[0] and b"RIFF" in heard[0]
        key = begin(browser, "Draw a blue circle")["thread_id"]
        until(lambda: provider.asked, 20)
        assert dictate(recording(), "/api/transcriptions?thread_id=" + key)[0] == 200
        assert thread(browser, key)["run"] is not None  # The answer went on.
        assert len(heard) == 2
        for content in (recording(loud=False), b"RIFF", recording(channels=2), recording(rate=4000), b""):
            assert dictate(content)[0] == 400
        assert dictate(recording(), Cookie=None)[0] == 401
        assert len(heard) == 2
        provider.gate.set()
        finished(browser, key)


# Live.

class Wire(FakeWire):
    models = []

    def open(self, _api_key, model):
        self.models.append(model)
        self.heard = []
        self.ready = True
        self.started.emit()

    def input_audio(self, pcm):
        self.heard.append(pcm)


class Phone:
    """A page that is talking."""
    def __init__(self, browser, **values):
        self.messages, self.sound, self.closed = [], b"", False
        self.pool = ThreadPoolExecutor(1)
        self.socket = connect(f"ws://{browser.host}/api/voice", sock=socket.create_connection(("127.0.0.1", browser.port)), origin=values.pop("origin", browser.origin),
                              additional_headers={**browser.extra, **({"Cookie": browser.cookie} if browser.cookie else {})}, proxy=None)
        self.socket.send(json.dumps(values))
        self.pool.submit(self._read)

    def _read(self):
        try:
            for message in self.socket:
                if isinstance(message, bytes):
                    self.sound += message
                else:
                    self.messages.append(json.loads(message))
        except ConnectionClosed:
            pass
        self.closed = True

    def tell(self, action, *values):
        self.socket.send(json.dumps({"do": action, "with": values}))

    def last(self, kind):
        return next((message for message in reversed(self.messages) if message["kind"] == kind), {})

    def hang_up(self):
        self.socket.close()
        self.pool.shutdown()


def in_background(work):
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(work)
        until(future.done, 25)
        return future.result()


@pytest.fixture
def talking(tmp_path, port, monkeypatch):
    monkeypatch.setattr(live_voice, "Microphone", FakeMic)
    monkeypatch.setattr(live_voice, "LiveSpeaker", FakeSpeaker)
    monkeypatch.setattr(live_voice, "LiveConnection", Wire)
    monkeypatch.setattr(Wire, "models", [])
    phones = []
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        def call(asking=browser, **values):
            values = {"generation": snapshot(browser)["generation"], "model": "gpt-live-1.1", **values}
            phone = in_background(lambda: Phone(asking, **values))
            phones.append(phone)
            until(lambda: phone.last("state").get("connected") or phone.closed, 20)
            return phone
        yield owner, browser, provider, call
        for phone in phones:
            in_background(phone.hang_up)


def live(owner):
    return owner.threads.session._voice


def tasks(owner):
    return live(owner).live.tasks.pending()


def test_a_spoken_request_runs_in_its_own_thread(talking):
    owner, browser, provider, call = talking
    owner.window.input.setPlainText("My own draft")
    phone = call()
    assert Wire.models == ["gpt-live-1.1"]
    view, current = live(owner).view, owner.window
    assert view is not current and phone.last("state")["thread_id"] == view.service.store.session_id
    wire = view._live_voice.transport

    in_background(lambda: phone.socket.send(b"\x01\x02" * 960))
    until(lambda: b"\x01\x02" in b"".join(wire.heard), 5)
    wire.audio_received.emit(b"\x00\x20" * 2400)
    until(lambda: phone.sound == b"\x00\x20" * 2400, 5)
    wire.assistant_text.emit("I will look.")

    mine = owner.manager.application_root.parent / "mine.txt"
    mine.write_text("Not for this request", encoding="utf-8")
    view.input.setPlainText("Unsent")
    view.attachment_tray.add_paths([mine])
    until(lambda: view.attachment_tray.references, 10)

    delegate(wire, "Plan my garden.")
    until(lambda: tasks(owner), 10)
    messages = finished(browser, view.service.store.session_id)
    until(lambda: not tasks(owner), 10)
    # What is said and asked stays off the screen, so it isn't sent either.
    assert all(message.keys() <= {"kind", "thread_id", "connected", "status"} for message in phone.messages)
    assert not any("look" in str(message) or "garden" in str(message) for message in phone.messages)
    assert [message["content"] for message in messages] == ["Plan my garden.", "Done"]
    # What the user prepared at the computer was neither sent nor removed.
    assert not any(message.get("attachments") for message in messages)
    assert view.input.toPlainText() == "Unsent" and view.attachment_tray.count == 1
    view.input.clear()
    view.attachment_tray.clear()
    assert owner.window is current and current.input.toPlainText() == "My own draft"
    assert view in owner.threads.views  # Kept while the phone talks.
    in_background(phone.hang_up)
    until(lambda: live(owner) is None and view not in owner.threads.views, 10)


def test_muting_sends_silence_and_spoken_tasks_run_in_turn(talking):
    owner, browser, provider, call = talking
    phone = call()
    controller, wire = live(owner).live, live(owner).live.transport
    phone.tell("mute", True)
    until(lambda: controller.muted, 5)
    wire.heard.clear()
    in_background(lambda: phone.socket.send(b"\x01\x02" * 960))
    until(lambda: wire.heard, 5)
    assert not any(b"".join(wire.heard))
    phone.tell("mute", False)
    until(lambda: not controller.muted, 5)

    delegate(wire, "Draw a blue circle.")
    until(lambda: provider.asked, 20)
    delegate(wire, "Plan my garden.", name="voice-2", time=9000)
    until(lambda: len(tasks(owner)) == 2, 10)
    key = phone.last("state")["thread_id"]
    # The square button of the chat stops the one that runs. The next one follows.
    assert browser.ask("POST", f"/api/threads/{key}/cancel", {"run_id": thread(browser, key)["run"]["run_id"]})[0] == 200
    until(lambda: not tasks(owner), 20)
    contents = [message["content"] for message in finished(browser, key) if message["role"] == "user"]
    assert contents == ["Draw a blue circle.", "Plan my garden."]


def test_voice_stays_with_a_running_task_when_the_phone_leaves(talking):
    owner, browser, provider, call = talking
    phone = call()
    key = phone.last("state")["thread_id"]
    delegate(live(owner).live.transport, "Draw a blue circle.")
    until(lambda: provider.asked, 20)
    in_background(phone.hang_up)
    until(lambda: live(owner) is None, 10)
    assert thread(browser, key)["run"]
    again = call(thread_id=key)  # Back while it still works.
    assert again.last("state")["connected"] and len(tasks(owner)) == 1
    in_background(again.hang_up)
    until(lambda: live(owner) is None, 10)
    provider.gate.set()
    assert finished(browser, key)[1]["images"]
    until(lambda: all(view.service.store.session_id != key for view in owner.threads.views), 10)


def test_only_one_call_and_only_from_a_signed_in_page(talking):
    owner, browser, provider, call = talking
    stranger = Browser(browser.port)
    for asking, origin in ((stranger, stranger.origin), (browser, "https://elsewhere.example"), (browser, None)):
        with pytest.raises(InvalidStatus):
            in_background(lambda: Phone(asking, origin=origin))
    assert live(owner) is None and not Wire.models
    for values in ({"model": "gpt-transcribe"}, {"model": ["gpt-live-1"]}, {"generation": "old"}, {"thread_id": "unknown"}, {"extra": 1}):
        refused = call(**values)
        until(lambda: refused.closed, 5)
        assert refused.last("ended")["message"] and live(owner) is None
    assert not Wire.models and len(owner.threads.views) == 1

    first = call()
    second = call()
    until(lambda: first.closed, 5)
    assert first.last("ended")["message"] == "Voice moved to another place." and second.last("state")["connected"]
    until(lambda: len(owner.threads.views) == 2, 10)
    in_background(lambda: second.socket.send(json.dumps({"do": "deleteLater", "with": []})))  # Not something a page can ask for.
    until(lambda: second.closed and live(owner) is None, 5)
    third = call()
    assert browser.ask("POST", "/api/sign-out", {})[0] == 200
    until(lambda: third.closed and live(owner) is None, 5)
    until(lambda: len(owner.threads.views) == 1, 10)


def test_spoken_requests_wait_for_typed_work_and_the_computer_can_take_over(talking):
    owner, browser, provider, call = talking
    key = begin(browser, "Draw a blue circle")["thread_id"]
    until(lambda: provider.asked, 20)
    phone = call(thread_id=key)
    view = live(owner).view
    view.input.setPlainText("My own draft")
    delegate(live(owner).live.transport, "Plan my garden.")
    until(lambda: tasks(owner), 10)
    assert tasks(owner)[0].state == "Queued" and view.worker.voice_task_id is None
    provider.gate.set()
    until(lambda: not tasks(owner), 20)
    messages = [message for message in finished(browser, key) if message["role"] == "user"]
    assert [message["content"] for message in messages] == ["Draw a blue circle", "Plan my garden."]
    assert view.input.toPlainText() == "My own draft"
    view.input.clear()
    view.service.select_voice_settings(model="gpt-live-1.2")
    view._open_voice()
    until(lambda: phone.closed, 10)
    assert view._live_voice.connected and isinstance(view._live_voice.microphone, FakeMic) and not view.client_talking
    refused = call(thread_id=key)
    until(lambda: refused.closed, 5)
    assert refused.last("ended")["message"] == "This thread is using voice on the computer."
    view._close_voice_view()


def test_voice_works_through_the_private_network(talking):
    owner, browser, provider, call = talking
    phone = Browser(browser.port, through=True)
    assert phone.sign_in()[0] == 200
    phone.ask("GET", "/")
    policy, allowed = (phone.response.headers[name] for name in ("Content-Security-Policy", "Permissions-Policy"))
    assert f"connect-src 'self' wss://{phone.host};" in policy and "microphone=(self)" in allowed
    assert call(phone).last("state")["connected"]
    phone.extra = {}  # Not from a device of the private network.
    with pytest.raises(InvalidStatus):
        in_background(lambda: Phone(phone))


def test_sound_that_was_held_up_reaches_openai_in_small_pieces(talking):
    owner, browser, provider, call = talking
    phone = call()
    wire = live(owner).live.transport
    sound = bytes(range(1, 241)) * 800  # Four seconds, after a stall of the network.
    in_background(lambda: [phone.socket.send(sound[at:at + 1920]) for at in range(0, len(sound), 1920)])
    until(lambda: len(b"".join(wire.heard)) == len(sound), 5)
    assert b"".join(wire.heard) == sound and max(map(len, wire.heard)) <= 7680
    assert not phone.closed


def test_a_silent_phone_and_a_locked_profile_end_the_call(talking, monkeypatch):
    owner, browser, provider, call = talking
    monkeypatch.setattr(session_voice, "_SILENT_SECONDS", 0.5)
    phone = call()
    until(lambda: phone.closed, 5)
    assert "stopped sending sound" in phone.last("ended")["message"]
    until(lambda: live(owner) is None and len(owner.threads.views) == 1, 10)
    monkeypatch.setattr(session_voice, "_SILENT_SECONDS", 60)
    phone = call()
    owner.threads.session.close()
    until(lambda: phone.closed, 10)
    assert phone.last("ended")["message"] == "O.R.S.I. is locked or closing."


def test_an_encrypted_profile_never_holds_a_readable_upload(tmp_path, port, monkeypatch):
    Provider(monkeypatch)
    with served(tmp_path, port, encrypted=True) as (owner, web):
        browser = Browser(port, through=True)
        assert browser.sign_in()[0] == 200
        secret = b"The synthetic code word is heliotrope."
        _, sent = upload(browser, secret, "sent.txt")
        _, unsent = upload(browser, secret, "unsent.txt")
        key = begin(browser, "Read this", files=[sent["file_id"]])["thread_id"]
        assert finished(browser, key)[0]["files"] == ["sent.txt"]
        store = owner.threads.root.store.attachment_store
        assert [reference.id for reference in store._drafts.values()] == [unsent["file_id"]]
        paths = []
        discard = store.discard_draft
        monkeypatch.setattr(store, "discard_draft", lambda reference: paths.append(reference.id) or discard(reference))
        owner.transition(owner.manager.lock)
        assert paths == [unsent["file_id"]]
        assert not any(b"heliotrope" in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
