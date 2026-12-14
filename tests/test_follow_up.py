"""Offline checks for turn isolation, projection boundaries and cancellation."""
import asyncio
import json
from threading import Event, Thread

import httpx
import pytest

from app.conversation.follow_up import FollowUp, _parse_suggestion
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.completion import CompletionMetadata, CompletionText
from app.inference.engine import InferenceEngine
from app.inference.hybrid import HybridInferenceEngine
from app.inference.summary_request import summary_token_limit
from app.runtime.cancellation import CancellationSource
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
