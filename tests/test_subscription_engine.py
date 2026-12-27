"""O.R.S.I.'s model loop on a subscription, against a scripted Codex. Nothing here reaches a provider."""
import base64
import json
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace

import pytest

from app.capabilities.contracts import CapabilityResult
from app.conversation.attachments import AttachmentStore
from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.inference.contracts import ModelCapabilityDefinition
from app.inference.hybrid import HybridInferenceEngine
from app.inference.openai_replay import REPLAY_KEY
from app.inference.protocol import (
    ModelResponseKind, model_capability_calls_message, model_capability_result_message)
from app.inference.summary_request import task_summary_request
from app.runtime.cancellation import CancellationSource
from app.security.confidentiality import capture_recipient, bind_recipient, inference_scope, is_remote
from app.subscription.codex_account import SubscriptionModel, Usage, UsageWindow
from app.subscription.codex_engine import CodexInferenceEngine
from app.subscription.codex_server import CLOSED, VIOLATION

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
MODELS = tuple(SubscriptionModel(id=name, name=name, max_input_tokens=100_000, max_output_tokens=8_000,
    supported_reasoning_efforts=("low", "high"), reasoning_effort="low", audio=name == "listener")
    for name in ("alpha", "listener"))
LOOKUP = ModelCapabilityDefinition(name="weather.lookup", description="Weather for a city.", input_schema={
    "type": "object", "additionalProperties": False, "required": ["city"],
    "properties": {"city": {"type": "string"}, "unit": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}}})


def text(value, identity="msg_1"):
    return {"type": "message", "id": identity, "role": "assistant", "phase": "final_answer",
            "content": [{"type": "output_text", "text": value}], "internal_chat_message_metadata_passthrough": {}}


def call(identity, arguments, name=None):
    from app.inference.openai_tools import responses_function_tools
    return {"type": "function_call", "id": "fc_" + identity, "call_id": identity, "arguments": json.dumps(arguments),
            "name": name or responses_function_tools((LOOKUP,))[0]["name"]}


class FakeServer:
    """Plays one scripted step for each request, with the messages that Codex 0.178 sends."""
    alive = True

    def __init__(self, *steps):
        self.steps = list(steps)
        self.threads, self.ended, self.injected, self.turns, self.answers = [], [], [], [], []
        self.queues, self.waiting = {}, {}

    def open_thread(self, **options):
        self.threads.append(options)
        return f"thread-{len(self.threads)}"

    def events(self, thread_id):
        return self.queues.setdefault(thread_id, SimpleQueue())

    def end_thread(self, thread_id, turn_id=None):
        self.ended.append((thread_id, turn_id))

    def request(self, method, params=None, *, timeout=30, cancelled=lambda: False):
        if method == "thread/inject_items":
            self.injected.append(params["items"])
        elif method == "turn/start":
            self.turns.append(params)
            self._play(params["threadId"], f"turn-{len(self.turns)}")
            return {"turn": {"id": f"turn-{len(self.turns)}"}}
        return {}

    def answer(self, request_id, value, *, success=True):
        self.answers.append((request_id, value))
        thread_id, turn_id, left = self.waiting[request_id]
        left.discard(request_id)
        if not left:
            self._play(thread_id, turn_id)

    def _play(self, thread_id, turn_id):
        step, queue = self.steps.pop(0), self.events(thread_id)
        def send(method, _id=None, **params):
            queue.put({"method": method, "id": _id, "params": {"threadId": thread_id, "turnId": turn_id, **params}})
        if callable(step):
            return step(send)
        calls = [item for item in step if item["type"] == "function_call"]
        for item in step:
            if item["type"] == "message":
                send("item/started", item={"type": "agentMessage", "id": item["id"]})
                for part in item["content"][0]["text"].split(" "):
                    send("item/agentMessage/delta", itemId=item["id"], delta=part + " ")
            send("rawResponseItem/completed", item=item)
        send("rawResponse/completed", responseId=f"resp_{len(self.turns)}_{len(self.steps)}", usage={
            "inputTokens": 100, "cachedInputTokens": 90, "outputTokens": 10, "reasoningOutputTokens": 4, "totalTokens": 110})
        requests = {"request-" + item["call_id"] for item in calls}
        for item in calls:
            self.waiting["request-" + item["call_id"]] = thread_id, turn_id, requests
            send("item/tool/call", _id="request-" + item["call_id"], callId=item["call_id"])
        if not calls:
            queue.put({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})


class FakeAccount:
    def __init__(self, server, home=None):
        self._server, self.home, self.models, self.default_model = server, home, MODELS, "alpha"
        self.recipient, self.revision, self.signed_in, self.usage, self.plan = "subscription:" + "a" * 64, 0, True, None, "plus"
        self.closed = False

    def ready_server(self, *, cancelled=lambda: False):
        return self._server

    def close(self):
        self.closed = True


def build(*steps, home=None):
    server = FakeServer(*steps)
    engine = CodexInferenceEngine(FakeAccount(server, home), owns_account=True)
    return engine, server


def settle(messages, response, output="sunny"):
    entry = model_capability_calls_message(response.capability_calls)
    entry[REPLAY_KEY] = response.openai_response.model_dump(mode="json")
    messages.append(entry)
    for item in response.capability_calls:
        messages.append(model_capability_result_message(item, CapabilityResult(
            call_id=item.provider_call_id, capability=item.capability, success=True, output={"weather": output},
            duration_ms=1).model_dump(mode="json")))


def start():
    return [{"role": "system", "content": "Policy."}, {"role": "user", "content": "Weather in Pecs and Oslo?"}]


def test_a_task_stays_in_one_codex_conversation_and_tools_wait_for_orsi():
    engine, server = build([call("a", {"city": "Pecs"}), call("b", {"city": "Oslo", "unit": "C"})], [text("Both sunny.")])
    messages = start()
    first = engine.respond_with_capabilities(messages, (LOOKUP,))
    # A field that the model left out is null, as O.R.S.I.'s strict schema expects.
    assert [item.arguments for item in first.capability_calls] == [{"city": "Pecs", "unit": None}, {"city": "Oslo", "unit": "C"}]
    assert server.answers == []
    settle(messages, first)
    messages.append({"role": "user", "content": "Also say hi."})  # Added while she worked.
    second = engine.respond_with_capabilities(messages, (LOOKUP,))
    assert second.assistant_text.strip() == "Both sunny."
    assert len(server.threads) == 1 and len(server.turns) == 1
    assert [identity for identity, _ in server.answers] == ["request-a", "request-b"]
    assert all('"sunny"' in value for _, value in server.answers)
    assert server.injected[1] == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Also say hi."}]}]
    assert second.completion.usage.cached_input_tokens == 90
    opened = server.threads[0]
    assert opened["baseInstructions"] == "Policy." and len(opened["dynamicTools"]) == 1


def test_a_changed_transcript_starts_again_and_interrupts_the_old_turn():
    engine, server = build([call("a", {"city": "Pecs"})], [text("Done.")])
    messages = start()
    settle(messages, engine.respond_with_capabilities(messages, (LOOKUP,)))
    messages[1] = {"role": "user", "content": "A compacted summary."}
    engine.respond_with_capabilities(messages, (LOOKUP,))
    assert len(server.threads) == 2 and server.ended == [("thread-1", "turn-1")] and server.answers == []
    assert [item["type"] for item in server.injected[1]] == ["message", "function_call", "function_call_output"]


@pytest.mark.parametrize("change", ["model", "effort", "tools"])
def test_model_effort_or_tool_changes_never_answer_the_old_turn(change):
    engine, server = build([call("a", {"city": "Pecs"})], [text("Done.")])
    messages, tools = start(), (LOOKUP,)
    response = engine.respond_with_capabilities(messages, tools)
    settle(messages, response)
    if change == "model":
        messages.append({"role": "user", "content": "Go on."})  # A tool turn itself cannot change its model.
        engine.select_model("listener")
    elif change == "effort":
        engine.select_reasoning_effort("high")
    else:
        tools += (LOOKUP.model_copy(update={"name": "weather.other"}),)
    engine.respond_with_capabilities(messages, tools)
    assert len(server.threads) == 2 and server.answers == []


def test_chat_replies_continue_with_only_the_new_message():
    engine, server = build([text("Hello.")], [text("Szia.", "msg_2")])
    seen = []
    engine.set_text_observer(seen.append)
    messages = start()
    reply = engine.respond(messages)
    messages += [{"role": "assistant", "content": str(reply), REPLAY_KEY: reply.openai_response.model_dump(mode="json")},
                 {"role": "user", "content": "In Hungarian?"}]
    assert engine.respond(messages).strip() == "Szia."
    assert len(server.threads) == 1 and [len(items) for items in server.injected] == [1, 1]
    assert seen[-1].strip() == "Szia."


def test_summaries_and_titles_stay_out_of_the_conversation_and_the_preview():
    engine, server = build([text("Summary.")], [text('{"title":"Tomatoes"}')])
    seen = []
    engine.set_text_observer(seen.append)
    with task_summary_request(500):
        summary = engine.respond(start())
    assert summary.completion.request_phase == "context_compaction"
    assert "Tomatoes" in engine.project_title(start(), cancellation=None)
    assert seen == [] and engine._conversations == {} and len(server.ended) == 2


def test_stopping_ends_the_turn_and_keeps_the_text_so_far():
    source = CancellationSource()
    def step(send):
        send("item/agentMessage/delta", itemId="m", delta="Half a rep")
        source.cancel()
    engine, server = build(step)
    engine.set_request_cancellation(source.token)
    result = engine.respond_with_capabilities(start(), (LOOKUP,))
    assert result.completion.interrupted and result.completion.failure_reason == "cancelled"
    assert server.ended == [("thread-1", "turn-1")] and engine._conversations == {}


@pytest.mark.parametrize("event", [
    {"method": VIOLATION}, {"method": "item/started", "item": {"type": "commandExecution"}},
    {"method": "item/started", "item": {"type": "webSearch"}}, {"method": "item/started", "item": {"type": "contextCompaction"}}])
def test_codex_can_never_act_on_its_own(event):
    engine, server = build(lambda send: send(event["method"], **({"item": event["item"]} if "item" in event else {})))
    with pytest.raises(CloudInferenceError, match="tool of its own"):
        engine.respond_with_capabilities(start(), (LOOKUP,))
    assert server.ended == [("thread-1", "turn-1")]


def test_a_call_that_codex_answers_itself_ends_the_conversation():
    engine, server = build([call("a", {"city": "Pecs"}, name="unknown_tool")])
    result = engine.respond_with_capabilities(start(), (LOOKUP,))
    assert result.kind == ModelResponseKind.PROTOCOL_FAILURE
    assert not result.capability_calls


@pytest.mark.parametrize("info,code", [
    ("usageLimitExceeded", CloudErrorCode.QUOTA), ("contextWindowExceeded", CloudErrorCode.CONTEXT_OVERFLOW),
    ("unauthorized", CloudErrorCode.AUTHENTICATION), ("serverOverloaded", CloudErrorCode.PROVIDER_UNAVAILABLE),
    ({"responseStreamDisconnected": {"httpStatusCode": 429}}, CloudErrorCode.RATE_LIMIT), ("somethingNew", CloudErrorCode.BAD_REQUEST)])
def test_failures_have_fixed_words_and_never_repeat_the_provider(info, code):
    engine, _ = build(lambda send: send("error", willRetry=False, error={
        "message": "private words", "codexErrorInfo": info, "additionalDetails": "private words"}))
    engine.account.usage = Usage((UsageWindow(300, 100, 1_900_000_000),))
    with pytest.raises(CloudInferenceError) as caught:
        engine.respond_with_capabilities(start(), (LOOKUP,))
    assert caught.value.code == code and "private" not in str(caught.value)
    if code == CloudErrorCode.QUOTA:
        assert "resets on" in str(caught.value) and engine.explain_failure(code) == str(caught.value)


def test_a_retry_inside_codex_replaces_the_first_attempt():
    def step(send):
        send("item/agentMessage/delta", itemId="m1", delta="Broken")
        send("error", willRetry=True, error={"codexErrorInfo": "responseStreamDisconnected"})
        send("item/agentMessage/delta", itemId="m2", delta="Whole.")
        send("rawResponseItem/completed", item=text("Whole.", "m2"))
        send("rawResponse/completed", responseId="resp_1", usage={})
        send("turn/completed", turn={"id": "turn-1"})
    engine, _ = build(step)
    assert engine.respond(start()) == "Whole."


def test_a_lost_process_is_reported_as_an_interrupted_reply():
    engine, _ = build(lambda send: send(CLOSED))
    result = engine.respond_with_capabilities(start(), (LOOKUP,))
    assert result.completion.failure_reason == "stream_connection"


def test_credentials_are_stopped_before_codex_sees_them():
    engine, server = build()
    secret = "sk-proj-" + "Ab1" * 16
    with pytest.raises(CloudInferenceError) as caught:
        engine.respond([{"role": "user", "content": "Use OPENAI_API_KEY=" + secret}])
    assert caught.value.code == CloudErrorCode.CREDENTIALS_IN_INPUT and secret not in str(caught.value)
    assert server.threads == []


def test_an_account_change_during_a_task_sends_nothing():
    engine, server = build([text("No.")])
    with bind_recipient(capture_recipient(engine)):
        engine.account.recipient, engine.account.revision = "subscription:" + "b" * 64, 1
        with pytest.raises(CloudInferenceError, match="recipient changed"):
            engine.respond(start())
    assert server.threads == []


def test_documents_are_read_here_and_images_are_sent(tmp_path):
    engine, server = build([text("Read.")])
    store = AttachmentStore(tmp_path)
    engine.set_attachment_store(store)
    note = store.import_bytes(b"The meeting is on Friday.", name="note.txt")
    image = store.import_bytes(PNG, name="dot.png")
    message = {"role": "user", "content": "Read these.", "attachments": [item.model_dump(mode="json") for item in (note, image)]}
    assert engine.count_context_message_tokens([message]) > 0
    engine.respond([message])
    parts = server.injected[0][0]["content"]
    assert [part["type"] for part in parts] == ["input_text", "input_text", "input_text", "input_image"]
    assert "The meeting is on Friday." in parts[1]["text"] and parts[3]["image_url"].startswith("data:image/png;base64,")


def test_an_attached_key_is_refused(tmp_path):
    engine, server = build()
    store = AttachmentStore(tmp_path)
    engine.set_attachment_store(store)
    note = store.import_bytes(("api_key = sk-proj-" + "Ab1" * 16).encode(), name="note.txt")
    with pytest.raises(Exception, match="credentials"):
        engine.respond([{"role": "user", "content": "Read.", "attachments": [note.model_dump(mode="json")]}])
    assert server.threads == []


def test_speech_goes_to_a_model_that_hears_and_leaves_no_recording(tmp_path):
    engine, server = build([text('{"transcript":" Hello there. "}')], home=tmp_path)
    assert engine.transcribe_voice(b"RIFF") == "Hello there."
    assert server.threads[0]["model"] == "listener" and server.turns[0]["input"][0]["type"] == "localAudio"
    assert list(tmp_path.iterdir()) == []


def test_speech_without_a_model_that_hears_says_so(tmp_path):
    from app.voice.recognizer import SpeechInputError
    engine, server = build(home=tmp_path)
    engine.account.models = MODELS[:1]
    with pytest.raises(SpeechInputError, match="no model that can transcribe"):
        engine.transcribe_voice(b"RIFF")
    assert server.threads == []


def test_an_image_is_imported_and_only_its_codex_copy_is_deleted(tmp_path):
    def step(send):
        folder = tmp_path / "generated_images" / "thread-1"
        folder.mkdir(parents=True)
        (folder / "image.png").write_bytes(PNG)
        (tmp_path / "generated_images" / "other").mkdir()
        send("item/started", item={"type": "imageGeneration", "id": "ig"})
        send("item/completed", item={"type": "imageGeneration", "id": "ig", "result": base64.b64encode(PNG).decode()})
        send("turn/completed", turn={"id": "turn-1"})
    engine, server = build(step, home=tmp_path)
    store = AttachmentStore(tmp_path / "attachments")
    engine.set_attachment_store(store)
    result = engine.generate_images([{"role": "user", "content": "A dot."}])
    assert len(result.generated_images) == 1 and server.threads[0]["config"] == {"features.image_generation": True}
    assert [path.name for path in (tmp_path / "generated_images").iterdir()] == ["other"]


def drawing(tmp_path, *items):
    def step(send):
        for item in items:
            send("item/completed", item=item)
        send("turn/completed", turn={"id": "turn-1"})
    engine, server = build(step, home=tmp_path)
    engine.set_attachment_store(AttachmentStore(tmp_path / "attachments"))
    return engine, server


def test_an_image_that_codex_only_names_is_read_from_it(tmp_path, monkeypatch):
    engine, server = drawing(tmp_path, {"type": "imageGeneration", "id": "ig", "status": "completed", "result": "", "fileId": "file"})
    request, asked = server.request, []

    def read(method, params=None, **options):
        if method != "thread/image/read":
            return request(method, params, **options)
        asked.append(params)
        assert not server.ended  # Codex forgets the picture with its conversation.
        return {"result": base64.b64encode(PNG).decode()}
    monkeypatch.setattr(server, "request", read)
    assert len(engine.generate_images([{"role": "user", "content": "A dot."}]).generated_images) == 1
    assert asked == [{"threadId": "thread-1", "turnId": "turn-1", "itemId": "ig", "index": 0}]


def test_words_instead_of_an_image_are_the_answer(tmp_path):
    engine, server = drawing(tmp_path, {"type": "agentMessage", "id": "m", "text": " I can't draw that person. "})
    answer = engine.generate_images([{"role": "user", "content": "A dot."}])
    assert answer == "I can't draw that person." and not answer.generated_images and not answer.completion.incomplete
    assert "say why" in server.threads[0]["baseInstructions"]


@pytest.mark.parametrize("items, code, words", [
    ([{"type": "imageGeneration", "id": "ig", "status": "failed", "result": "",
       "failure": {"type": "usageLimitExceeded", "limitId": "images", "resetsAt": 1798400000}},
      {"type": "agentMessage", "id": "m", "text": "Sorry."}], "quota", r"image limit of your ChatGPT plan\. It resets on "),
    ([{"type": "imageGeneration", "id": "ig", "status": "failed", "result": ""}], "provider_unavailable", "could not make this image"),
    ([], "provider_unavailable", "without making an image"),
])
def test_a_missing_image_is_explained(tmp_path, items, code, words):
    engine, server = drawing(tmp_path, *items)
    with pytest.raises(CloudInferenceError, match=words) as caught:
        engine.generate_images([{"role": "user", "content": "A dot."}])
    assert caught.value.code == code and server.ended


def test_the_mode_is_a_recipient_of_its_own_and_never_falls_back():
    engine, server = build(lambda send: send("error", willRetry=False, error={"codexErrorInfo": "serverOverloaded"}))
    local = SimpleNamespace(context_length=4096, max_response_tokens=512, respond=lambda messages: pytest.fail("fallback"))
    hybrid = HybridInferenceEngine(local=local, cloud=None, subscription=engine, default_mode="local", fallback_to_local=True)
    assert hybrid.available_modes == ("local", "subscription") and inference_scope(hybrid) == "local"
    hybrid.set_mode("subscription")
    assert is_remote(hybrid) and inference_scope(hybrid) == "subscription:" + "a" * 64
    assert hybrid.context_length == 108_000
    with pytest.raises(CloudInferenceError, match="overloaded"):
        hybrid.respond(start())
    assert hybrid.mode == "subscription"
    hybrid.select_cloud_model("listener")
    hybrid.select_cloud_reasoning("high")
    assert hybrid.remote_model_catalog.current_profile.reasoning_effort == "high" and hybrid.cloud_model_catalog is None
    hybrid.close()
    assert engine.account.closed
