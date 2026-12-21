"""Independent cloud web requests with simulated public responses only."""
from concurrent.futures import ThreadPoolExecutor
import os
import sys
from threading import Barrier, Event

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.capabilities.web import _worker_result
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.protocol import ModelCapabilityCall, ModelResponse
from app.runtime.cancellation import CancellationSource
from app.settings.agent import AgentFeatureConfig
from app.settings.web import WebSearchSettings
from tests.test_t3_orchestration import Replay


def search(index):
    return ModelCapabilityCall(provider_call_id=f"query-{index}", capability="web.search",
                               arguments={"query": f"public fixture {index}"})


def page(index):
    return ModelCapabilityCall(provider_call_id=f"page-{index}", capability="web.read",
                               arguments={"url": f"https://example.org/{index}"})


@pytest.fixture
def threads(tmp_path):
    services = []
    settings = WebSearchSettings()

    def create(calls):
        model = Replay([ModelResponse.calls(tuple(calls)), ModelResponse.text("Research finished.")])
        runtime = build_agent_runtime(model, config=AgentFeatureConfig(
            filesystem_stat_enabled=True, web_search_enabled=True), portable_root=tmp_path,
            state_directory=tmp_path / "state", web_settings=settings,
            workstation_agent=services[0].agent_runtime if services else None)
        store = ConversationStore(tmp_path / f"chat-{len(services)}.json")
        service = ConversationService(model, store, agent_runtime=runtime,
                                      portable_root=tmp_path, web_settings=settings)
        services.append(service)
        return service

    yield create
    for service in reversed(services):
        service.shutdown()


@pytest.mark.parametrize("count,size", [(1, 16), (6, 3)])
def test_all_approved_searches_can_overlap_across_and_within_threads(threads, monkeypatch, count, size):
    rendezvous = Barrier(count * size, timeout=10)
    queries = []

    def perform(request, *, timeout, cancellation):
        queries.append(request["arguments"]["query"])
        rendezvous.wait()
        return {"results": [], "status": "no_results", "content_is_untrusted": True}

    monkeypatch.setattr("app.capabilities.web.run_web_worker", perform)
    services = [threads(search(i * size + j) for j in range(size)) for i in range(count)]
    for service in services:
        service.set_tool_approval_required(False)
    with ThreadPoolExecutor(max_workers=count) as pool:
        runs = [pool.submit(service.run, "Search the public web for each fixture.") for service in services]
        assert all(run.result(timeout=25) == "Research finished." for run in runs)
    assert len(set(queries)) == len(queries) == count * size
    for i, service in enumerate(services):
        assert service.agent_runtime.executor is services[0].agent_runtime.executor
        assert len(service.agent_runtime.approval_manager.records) == size
        receipts = service.store.turns()[0].settled_calls
        assert [item.call.provider_call_id for item in receipts] == [f"query-{i * size + j}" for j in range(size)]
        assert all(item.result.success for item in receipts)
        assert "web-only batch" in str(service.agent_runtime.model.requests[0][0])


def test_individual_reviews_overlap_approved_work_and_preserve_order(threads, monkeypatch):
    service = threads([search(1), search(2), page(3), search(4)])
    runtime = service.agent_runtime
    started, read = Event(), Event()
    reviews, sent = [], []

    def review(record):
        reviews.append(record.approval_preview)
        if len(reviews) == 2:
            assert started.wait(5)
        runtime.resolve_approval(record.approval_id, len(reviews) != 2)

    def perform(request, **kwargs):
        args = request["arguments"]
        sent.append(args.get("query") or args["url"])
        if request["operation"] == "read":
            read.set()
            return {"url": args["url"], "text": "Test evidence", "content_is_untrusted": True}
        if args["query"].endswith("1"):
            started.set()
            assert read.wait(5)
            return _worker_result("search", b'{"success":false,"reason":"blocked"}')
        return _worker_result("search", b'{"success":false,"reason":"rate_limited"}')

    monkeypatch.setattr("app.capabilities.web.run_web_worker", perform)
    runtime.set_approval_requester(review)
    service.run("Search the public web and read the supplied page.")
    assert len(reviews) == 4 and "public fixture 2" in reviews[1] and "https://example.org/3" in reviews[2]
    assert sorted(sent) == ["https://example.org/3", "public fixture 1", "public fixture 4"]
    first, denied, success, last = service.store.turns()[0].settled_calls
    assert "challenged" in first.result.error.message
    assert denied.result.metadata["authorization_denied"]
    assert success.result.success and success.result.output["url"] == "https://example.org/3"
    assert "rate-limited" in last.result.error.message and len(runtime.model.requests) == 2


def test_cancel_review_stops_running_and_unsent_web_calls(threads, tmp_path, monkeypatch):
    service = threads([search(1), page(2), search(3)])
    runtime = service.agent_runtime
    source, started, stopped = CancellationSource(), Event(), Event()
    reviews, sent = [], []

    def perform(request, *, cancellation, timeout):
        sent.append(request)
        started.set()
        assert cancellation.wait(5)
        stopped.set()
        cancellation.raise_if_cancelled()

    def review(record):
        reviews.append(record.approval_id)
        if len(reviews) == 1:
            runtime.resolve_approval(record.approval_id, True)
        else:
            assert started.wait(5)
            source.cancel()

    monkeypatch.setattr("app.capabilities.web.run_web_worker", perform)
    runtime.set_approval_requester(review)
    outcome = runtime.run([{"role": "user", "content": "Search the web."}], session_id="fixture",
        turn_id="turn", portable_root=tmp_path, allowed_read_roots=(tmp_path,), cancellation=source.token)
    assert outcome.status == AgentRunStatus.CANCELLED
    assert len(reviews) == 2 and len(sent) == 1 and stopped.is_set()
    assert len(runtime.model.requests) == 1


def test_web_batch_validates_each_destination_and_rechecks_settings(threads, monkeypatch):
    invalid = ModelCapabilityCall(provider_call_id="invalid", capability="web.read",
                                  arguments={"url": "https://127.0.0.1/private"})
    service = threads([invalid, search(1), page(2)])
    runtime = service.agent_runtime
    reviews, sent, started = [], [], Event()

    def review(record):
        reviews.append(record.approval_preview)
        if len(reviews) == 2:
            assert started.wait(5)
            runtime.registry.resolve("web.read").access.settings.select(False)
        runtime.resolve_approval(record.approval_id, True)

    def perform(request, **kwargs):
        sent.append(request)
        started.set()
        return {"results": [], "status": "no_results", "content_is_untrusted": True}

    runtime.set_approval_requester(review)
    monkeypatch.setattr("app.capabilities.web.run_web_worker", perform)
    service.run("Check the requested sources.")
    assert len(reviews) == 2 and "public fixture 1" in reviews[0] and "example.org/2" in reviews[1]
    assert len(sent) == 1 and sent[0]["operation"] == "search"
    invalid, search_result, disabled = service.store.turns()[0].settled_calls
    assert invalid.result.error.code == "invalid_arguments" and search_result.result.success
    assert disabled.result.error.code == "disabled_capability"


def test_worker_start_failure_retains_prior_result_and_stops_batch(threads, tmp_path, monkeypatch):
    service = threads([search(1), search(2), search(3)])
    runtime = service.agent_runtime
    runtime.set_tool_approval_required(False)
    original = ThreadPoolExecutor.submit
    sent = []

    def submit(self, fn, *args, **kwargs):
        if len(runtime.approval_manager.records) == 2:
            raise RuntimeError("Simulated worker launch failure")
        return original(self, fn, *args, **kwargs)

    def perform(request, **kwargs):
        sent.append(request)
        return {"results": [], "status": "no_results", "content_is_untrusted": True}

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submit)
    monkeypatch.setattr("app.capabilities.web.run_web_worker", perform)
    outcome = runtime.run([{"role": "user", "content": "Search the web."}], session_id="fixture",
        turn_id="turn", portable_root=tmp_path, allowed_read_roots=(tmp_path,), settled_batch_observer=lambda _: None)
    assert outcome.status == AgentRunStatus.INTERNAL_FAILURE
    assert len(sent) == len(outcome.settled_calls) == 1 and outcome.settled_calls[0].result.success
    assert len(runtime.approval_manager.records) == 2 and len(runtime.model.requests) == 1


def test_changed_reference_blocks_next_dispatch_and_preserves_approved_results(threads, tmp_path, monkeypatch):
    service = threads([search(1), search(2), search(3)])
    runtime = service.agent_runtime
    rendezvous = Barrier(2, timeout=5)
    reviews = []

    def review(record):
        reviews.append(record.approval_id)
        runtime.resolve_approval(record.approval_id, True)

    def perform(request, **kwargs):
        rendezvous.wait()
        return {"results": [], "status": "no_results", "content_is_untrusted": True}

    def guard(*args):
        return "Skill reference changed." if len(reviews) >= 2 else None

    runtime.set_approval_requester(review)
    monkeypatch.setattr("app.capabilities.web.run_web_worker", perform)
    outcome = runtime.run([{"role": "user", "content": "Search the web."}], session_id="fixture",
        turn_id="turn", portable_root=tmp_path, allowed_read_roots=(tmp_path,), continuation_guard=guard)
    assert outcome.status == AgentRunStatus.INCOMPLETE and outcome.message == "Skill reference changed."
    assert len(reviews) == len(outcome.settled_calls) == 2 and all(r.result.success for r in outcome.settled_calls)


@pytest.mark.skipif(os.name != "nt", reason="Windows owned process integration")
def test_six_owned_web_workers_have_independent_input_and_output(threads, monkeypatch):
    from app.runtime.owned_process import start_owned_process

    processes = []
    launched = Barrier(6, timeout=8)
    # Keep the real process/pipe transport. Replace only the network entry
    # point with a synthetic responder that waits for its own input.
    program = (
        "import json, sys\n"
        "data = json.load(sys.stdin)\n"
        "print(json.dumps({'success':True,'output':{'text':data['arguments']['query']}}))"
    )

    def launch(command, **kwargs):
        process = start_owned_process([sys.executable, "-I", "-B", "-c", program], **kwargs)
        processes.append(process)
        try:
            launched.wait()
        except Exception:
            process.close()
            raise
        return process

    monkeypatch.setattr("app.capabilities.web.start_owned_process", launch)
    service = threads(search(i) for i in range(6))
    service.set_tool_approval_required(False)
    service.run("Search the public web.")
    assert len(processes) == 6 and all(process.poll() is not None for process in processes)
    receipts = service.store.turns()[0].settled_calls
    assert all(item.result.success and item.result.output["owned_processes_released"] for item in receipts)
    assert [item.result.output["text"] for item in receipts] == [f"public fixture {i}" for i in range(6)]
