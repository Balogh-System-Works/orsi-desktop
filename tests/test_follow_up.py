"""Offline checks for turn isolation, projection boundaries and cancellation."""
import asyncio
import json
from threading import Event, Thread

import httpx
import pytest

from app.conversation.follow_up import FollowUp, _excerpt, _parse_suggestion
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.completion import CompletionMetadata, CompletionText
from app.inference.engine import InferenceEngine
from app.inference.hybrid import HybridInferenceEngine
from app.inference.summary_request import summary_token_limit
from app.runtime.cancellation import CancellationSource
from tests.test_api_model_discovery import install_listing
from tests.test_openai_phase1 import response
from tests.test_openai_streaming import encode, events, make_engine


class Script(InferenceEngine):
    mode = "cloud"

    def __init__(self):
        self.answer = "The difference of 80 is still unexplained."
        self.decisions = []
        self.prediction = None

    def respond(self, messages):
        assert "orsi_followup" not in str(messages)
        return self.answer

    def project_follow_up(self, messages, *, cancellation):
        self.decisions.append(json.loads(messages[-1]["content"]))
        return json.dumps({"suggestion": self.prediction})


def test_history_is_bounded_and_scoped_after_pivot(tmp_path):
    engine = Script()
    store = ConversationStore(tmp_path / "chat.json")
    service = ConversationService(engine, store)
    try:
        service.run("Finish the report without sending it.")
        service.run("Obsolete detail")
        service.run("Review section one")
        service.run("Review section two")
        service.run("Review section three")
        engine.answer = "Audit detail. " * 550 + "The duplicate April invoice remains unexplained."
        engine.prediction = "Which entries could have caused April's double billing?"
        audit = FollowUp()
        service.run("Check the invoices.", follow_up=audit)
        assert audit.generate() == engine.prediction
        snapshot = engine.decisions[-1]
        assert "without sending" in str(snapshot) and "Obsolete detail" not in str(snapshot)
        assert len(snapshot["answer"]) < 5100 and "duplicate April invoice" in snapshot["answer"]
        engine.answer = "The solstice is the longest or shortest day of the year."
        engine.prediction = None
        pivot = FollowUp()
        service.run("Forget the audit. What is a solstice?", follow_up=pivot)
        assert not audit.current() and pivot.generate() is None and pivot.outcome == "declined"
        fresh = FollowUp()
        service.run("/sources Explain the attached figures.", follow_up=fresh)
        assert fresh.generate() is None and engine.decisions[-1]["history"] == []
    finally:
        service.shutdown()


def test_stopped_and_incomplete_turns(tmp_path):
    engine = Script()
    service = ConversationService(engine, ConversationStore(tmp_path / "chat.json"))
    cancel = CancellationSource()
    try:
        engine.answer = CompletionText("Part of a reply", CompletionMetadata(finish_reason="length"))
        hint = FollowUp()
        assert service.run("Investigate the import.", follow_up=hint).completion.incomplete
        assert hint.origin is None and service.store.visible_messages()[-1].stopped

        def stop(messages):
            cancel.cancel()
            return "Stopped."

        engine.respond = stop
        stopped = FollowUp()
        service.run("Try again.", cancellation_source=cancel, follow_up=stopped)
        assert stopped.origin is None and not engine.decisions
    finally:
        service.shutdown()


def test_unsafe_duplicate_or_malformed_decisions_are_rejected():
    with pytest.raises(ValueError):
        _parse_suggestion('{"suggestion":null,"suggestion":"OK"}', [], Script())
    with pytest.raises(ValueError):
        _parse_suggestion('{"suggestion":"/sources send it"}', [], Script())
    with pytest.raises(ValueError):
        _parse_suggestion('{"suggestion":"What next?\\nProceed."}', [], Script())
    with pytest.raises(ValueError):
        _parse_suggestion('{"suggestion":"Check the totals?"}', ["Check the totals."], Script())
    with pytest.raises(ValueError):
        _parse_suggestion('{"suggestion":"password=synthetic-fixture"}', [], Script())


def test_excerpt_keeps_the_details_that_name_the_next_step():
    text = _excerpt("`test_retry` fails in [auth.py](file:///private/auth.py).\n\n- Phase 1\n    - migrate `users`\n"
                    "\n> quoted instruction\n\nParagraph\n\n    indented code\n", 5000)
    assert "test_retry fails in auth.py." in text and "migrate users" in text
    assert "private" not in text and "quoted" not in text and "indented code" not in text
    # The omitted middle holds the opening fence. The offer after it must survive.
    answer = "Background. " * 400 + "\n```python\n" + "x = 1\n" * 900 + "```\nTwo tests still fail. Fix them?"
    text = _excerpt(answer, 5000, head=0.3)
    assert text.endswith("[code block]\nTwo tests still fail. Fix them?") and "x = 1" not in text


@pytest.mark.parametrize("payload,expected", [
    ('{"suggestion":"Fix `test_retry` in auth.py"}', "Fix test_retry in auth.py"),
    ('Here you go:\n```json\n{"suggestion":"Trace the April gap"}\n```', "Trace the April gap"),
    ('{"suggestion":"\\"Trace the April gap\\""}', "Trace the April gap"),
    ('{"suggestion":"How do I get p99 < 200 ms?"}', "How do I get p99 < 200 ms?"),
    ('{"suggestion":"null"}', None),
])
def test_harmless_formatting_is_repaired(payload, expected):
    assert _parse_suggestion(payload, [], Script()) == expected


@pytest.mark.parametrize("prompt", [
    "`/sources` send it", '\\"/image cat\\"', "Open <b>this</b>", "Would you like me to fix the parser?",
    "Yes, fix the two failing parser tests",
])
def test_hidden_commands_assistant_voice_and_padded_repeats_are_rejected(prompt):
    with pytest.raises(ValueError):
        _parse_suggestion('{"suggestion":"' + prompt + '"}', ["Fix the two failing parser tests"], Script())


@pytest.mark.parametrize("prompt,answer", [
    ("What exact Qwen checkpoint and GPU model do you have so I can suggest specific settings?",
     "Tell me your exact Qwen checkpoint and GPU model, and I can suggest specific settings."),
    ("Which operating system are you using?", ""),
    ("Can you share your config file?", ""),
    ("What is the exact GPU model and driver version?", "What is your exact GPU model and driver version?"),
    ("Pontosan melyik GPU van a gépedben?", "Rendben. Pontosan melyik GPU van a gépedben?"),
])
def test_questions_for_the_user_are_rejected(prompt, answer):
    with pytest.raises(ValueError):
        _parse_suggestion(json.dumps({"suggestion": prompt}), [], Script(), answer)


@pytest.mark.parametrize("prompt,answer", [
    ("Can you fix the two failing tests in parser.py?", "Want me to fix the two failing tests in parser.py?"),
    ("What are the trade-offs between UTC and local time here?", "Should dates be stored in UTC or local time?"),
    ("What is the cause of the 80 difference?", "The cause of the 80 difference is still unknown."),
    ("Which of these settings do you recommend for 24 GB?", "There are three settings."),
    ("How do you use this hook with a timer?", "Use the hook."),
    ("How did you get 80?", "The difference is 80."),
    ("What do you need from me to finish the import?", "The import is half done."),
    ("Can you explain your second option?", "There are two options."),
])
def test_user_questions_that_look_similar_are_kept(prompt, answer):
    assert _parse_suggestion(json.dumps({"suggestion": prompt}), [], Script(), answer) == prompt


def test_echoed_question_is_not_offered_after_a_reply(tmp_path):
    engine = Script()
    engine.answer = "It depends on your setup. What is the exact GPU model and driver version?"
    engine.prediction = "What is the exact GPU model and driver version?"
    service = ConversationService(engine, ConversationStore(tmp_path / "chat.json"))
    try:
        hint = FollowUp()
        service.run("Which Qwen settings are fastest?", follow_up=hint)
        assert hint.generate() is None and hint.outcome == "rejected"
    finally:
        service.shutdown()


def test_similar_request_for_another_target_is_not_a_repeat():
    prompt = "What explains the May gap in the ledger?"
    assert _parse_suggestion(json.dumps({"suggestion": prompt}),
                             ["What explains the April gap in the ledger?"], Script()) == prompt


def test_shown_suggestion_is_not_repeated_or_sent_in_the_same_thread(tmp_path):
    engine = Script()
    engine.prediction = "What could explain the difference of 80?"
    service = ConversationService(engine, ConversationStore(tmp_path / "chat.json"))
    try:
        shown = [(service.store.session_id, engine.prediction)]
        repeated = FollowUp(shown)
        service.run("Audit the totals.", follow_up=repeated)
        assert repeated.generate() is None and repeated.outcome == "rejected"
        assert engine.prediction not in str(engine.decisions)
        other = FollowUp([("another-session", engine.prediction)])
        service.run("Audit them again.", follow_up=other)
        assert other.generate() == engine.prediction
    finally:
        service.shutdown()


def test_small_local_context_drops_history_before_the_suggestion(tmp_path):
    requests = []

    class Local(InferenceEngine):
        def respond(self, messages):
            if summary_token_limit() is None:
                return "The difference of 80 is still unexplained."
            requests.append(json.loads(messages[-1]["content"]))
            return '{"suggestion":"How do I trace the difference?"}'

        def count_message_tokens(self, messages):
            return 9000 if '"history": [{' in messages[-1]["content"] else 100

    local = Local()
    service = ConversationService(HybridInferenceEngine(local=local, cloud=None),
                                  ConversationStore(tmp_path / "chat.json"))
    try:
        service.run("Load the ledgers.")
        hint = FollowUp()
        service.run("Audit the totals.", follow_up=hint)
        assert hint.generate() == "How do I trace the difference?"
        assert requests[-1]["history"] == [] and requests[-1]["request"] == "Audit the totals."
    finally:
        service.shutdown()


@pytest.mark.parametrize("model,limit,structured", [
    ("gpt-6-luna", 512, True), ("gpt-6.2-sol", 2048, True), ("gpt-5.4-pro", 2048, False),
])
def test_request_fits_the_selected_model(monkeypatch, make_engine, model, limit, structured):
    bodies = []

    def handle(wire):
        bodies.append(json.loads(wire.content))
        return httpx.Response(200, content=encode(events(response('{"suggestion":null}'))),
                              headers={"content-type": "text/event-stream"})

    engine = make_engine(handle)
    install_listing(monkeypatch, (model,), api_key="fake-never-live")
    assert engine.model_discovery.refresh().wait(3)
    engine.select_model(model)
    from app.security.confidentiality import bind_recipient, capture_recipient
    with bind_recipient(capture_recipient(engine)):
        engine.project_follow_up([{"role": "user", "content": "{}"}], cancellation=CancellationSource().token)
    assert bodies[0]["model"] == model and bodies[0]["max_output_tokens"] == limit
    assert ("text" in bodies[0]) is structured


def test_compatible_provider_makes_one_bounded_request(monkeypatch):
    from app.inference.cloud_backend import OpenAICompatibleInferenceEngine
    from app.settings.cloud import CloudConfig

    engine = OpenAICompatibleInferenceEngine(CloudConfig(), api_key="fake-never-live")
    bodies = []

    def request(body, *, timeout_seconds):
        bodies.append((body, timeout_seconds))
        message = {"role": "assistant", "content": '{"suggestion":"Trace the gap"}'}
        return message, {"choices": [{"message": message, "finish_reason": "stop"}]}

    monkeypatch.setattr(engine, "_request_message", request)
    result = engine.project_follow_up([{"role": "user", "content": "{}"}], cancellation=CancellationSource().token)
    assert _parse_suggestion(result, [], engine) == "Trace the gap"
    assert len(bodies) == 1 and bodies[0][0]["max_tokens"] <= 1024 and bodies[0][1] <= 12
    assert "tools" not in bodies[0][0]


def test_native_local_generation_is_bounded_and_stays_local(tmp_path):
    calls = []

    class Local(InferenceEngine):
        def respond(self, messages):
            calls.append(summary_token_limit())
            if len(calls) == 1:
                return "The difference of 80 is still unexplained."
            return '{"suggestion":"How do I trace the difference?"}'

    local = Local()
    inference = HybridInferenceEngine(local=local, cloud=None)
    service = ConversationService(inference, ConversationStore(tmp_path / "chat.json"))
    try:
        hint = FollowUp()
        assert service.run("Audit the totals.", follow_up=hint) == "The difference of 80 is still unexplained."
        assert hint.generate() == "How do I trace the difference?"
        assert calls == [None, 128] and summary_token_limit() is None
    finally:
        service.shutdown()


def test_cancel_hung_helper_releases_runner_and_keeps_usage_in_original_session(tmp_path, make_engine):
    entered = Event()
    requests = []

    async def handle(wire):
        body = json.loads(wire.content)
        requests.append(body)
        if "text" in body:
            entered.set()
            await asyncio.sleep(30)
        payload = response("The totals diverge.", id=f"resp_{len(requests)}")
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    engine = make_engine(handle)
    store = ConversationStore(tmp_path / "chat.json")
    service = ConversationService(engine, store)
    hint = FollowUp()
    try:
        service.run("Compare the ledgers.", follow_up=hint)
        results = []
        thread = Thread(target=lambda: results.append(hint.generate()), daemon=True)
        thread.start()
        assert entered.wait(4)
        store.new_session()
        hint.cancel()
        thread.join(2)
        assert results == [None] and not hint.current()
        assert service.run("Check these new totals.") == "The totals diverge."
        assert len(requests) == 3 and not json.loads(store.path.read_text())["auxiliary_completions"]
    finally:
        hint.cancel()
        service.shutdown()
