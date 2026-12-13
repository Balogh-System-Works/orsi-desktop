"""One accepted reply, independent of evidence completeness. No network or live models."""
import json

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.agent.goals import TaskGoal, finish_goal
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.protocol import ModelResponse
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from app.settings.compaction import CompactionConfig
from app.settings.web import WebSearchSettings
from app.web import worker
from tests.test_inspection_assessment import assess
from tests.test_skill_reference_requirements import activate, conversation, package, page, STATIC, MOTION
from tests.test_t3_inspection_followthrough import image_messages, inspector
from tests.test_t3_orchestration import Replay, call, harness
from tests.test_visual_hardening import BROKEN, guard_against_screenshots, preview


@pytest.mark.parametrize("prompt,answer", [
    ("Hello", "Hello!"),
    ("Give me a title.", "Winter light"),
    ("Stop now. Do nothing else.", "Stopped."),
    ("Draft two sections.", "The introduction is ready. The second section is unfinished."),
])
def test_plain_responses_do_not_acquire_verification(harness, prompt, answer):
    make, *_ = harness
    service, _, model = make([ModelResponse.text(answer)])
    streamed = []
    if prompt == "Hello":
        def chat(messages):
            model.requests.append((messages, ()))
            model.preview(answer)
            return answer
        model.respond = chat
        model.supports_text_streaming = True
        model.set_text_observer = lambda observer: setattr(model, "preview", observer)
    assert service.run(prompt, text_observer=streamed.append) == answer
    assert streamed == ([answer] if prompt == "Hello" else [])
    outcome = service.store.turns()[0].outcome
    assert outcome.status == AgentRunStatus.COMPLETED and outcome.fulfillment == "unknown"
    assert outcome.completion.verification is None and "verification" not in outcome.completion.model_dump()
    assert len(model.requests) == 1 and not outcome.capability_calls


def test_failed_assertion_without_pixels_finishes_once(inspector, tmp_path, monkeypatch):
    runtime, model, tool, args, _, approvals, _, _, app, project = inspector(real=True)
    guard_against_screenshots(monkeypatch, app)
    (project / "index.html").write_text(BROKEN)
    args = dict(preview(args), capture_screenshots=False, steps=[
        dict(action="visible", target="button"), dict(action="text", target="h1", value="Absent heading")])
    final = "The button was visible. The heading assertion failed. Appearance remains unverified."
    model.responses = iter([call("project.inspect", args), ModelResponse.text(final)])
    policy = HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)
    store = ConversationStore(app / "conversation.json")
    service = ConversationService(model, store, agent_runtime=runtime, portable_root=app,
                                  allowed_read_roots=(tmp_path,), host_access_policy=policy)
    previews = []
    try:
        answer = service.run("Check the button and heading without screenshots. Report the result and stop.",
                             text_observer=previews.append)
        assert answer == final and not previews  # Agent replies publish only at commit.
        outcome = service._turn_result
        assert outcome.status == AgentRunStatus.COMPLETED and outcome.fulfillment == "unknown"
        assert len(model.requests) == outcome.inference_requests == 2 and len(approvals) == 1
        settled, = outcome.settled_calls
        assert settled.result.success and settled.result.output["inspection_complete"]
        assert not settled.result.output["passed"] and not outcome.inspection_evidence
        assert not tool.take_images(settled.result.call_id) and not image_messages(model.requests[-1][0])
        summary = answer.completion.verification
        assert summary.has_unresolved_findings
        check, = summary.inspections
        assert check.inspection_complete and check.automated == "failed"
        assert (check.passed_assertions, check.failed_assertions) == (1, 1)
        region, = check.regions
        assert region.advisory_count == 3 and not region.captured and not region.delivered
        assert region.model_assessment is None
        assert all(c.verification is None for c in outcome.completion_history)
        turn, = store.turns()
        assert store.finish_turn(turn.turn_id, outcome) == final
        reopened = ConversationStore(store.path)
        assert reopened.turns()[0].outcome.completion.verification == summary
        assert [m["content"] for m in reopened.messages() if m["role"] == "assistant"] == [final]
        assert len(model.requests) == 2
    finally:
        service.shutdown()


@pytest.mark.parametrize("vision,status", [
    ("none", None), ("cloud", None), ("cloud", "uncertain"), ("cloud", "incomplete"),
    ("cloud", "no_defect_seen"), ("cloud", "defect"),
])
def test_capture_delivery_and_report_are_independent(inspector, vision, status):
    _, model, _, args, run, *_ = inspector(vision=vision)
    reports = [assess(status, "Scope limited to this image.")] if status else []
    model.responses = iter([call("project.inspect", args), *reports, ModelResponse.text("Final.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 2 + len(reports)
    check, = result.completion.verification.inspections
    region, = check.regions
    assert check.automated == "passed" and region.captured
    assert region.delivered == (vision == "cloud") and region.model_assessment == status
    assert result.completion.verification.has_unresolved_findings == (status == "defect")


def test_fresh_no_defect_report_keeps_advisories(inspector):
    _, model, _, args, run, *_rest, project = inspector(real=True)
    (project / "index.html").write_text(BROKEN)
    model.responses = iter([call("project.inspect", preview(args)), assess("no_defect_seen", "This viewport only."),
                            ModelResponse.text("No defect seen. Structural warnings remain.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 3
    summary = result.completion.verification
    check, = summary.inspections
    region, = check.regions
    assert not check.stale and check.automated == "passed"
    assert region.model_assessment == "no_defect_seen" and region.region == (0, 0, 1280, 800)
    assert region.advisory_count == 3 and summary.has_unresolved_findings


def test_unavailable_summary_never_reopens_a_reply(inspector, monkeypatch):
    import app.agent.verification_summary as reporting

    def malformed(*args):
        raise ValueError("private diagnostic detail")

    monkeypatch.setattr(reporting, "_inspections", malformed)
    _, model, _, args, run, _, executions, *_ = inspector()
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Stopping here.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and result.assistant_text == "Stopping here."
    assert result.completion.verification.unavailable and result.completion.verification.has_limitations
    assert "private diagnostic" not in result.model_dump_json()
    assert run() == result and len(model.requests) == 2 and len(executions) == 1


def test_summary_yields_to_answer_and_receipts_at_history_limit(inspector, tmp_path, monkeypatch):
    _, model, _, args, run, *_ = inspector()
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Reviewed only this viewport.")])
    outcome = run()
    assert outcome.completion.verification.inspections
    store = ConversationStore(tmp_path / "limited.json")
    turn_id = store.begin_turn("Check this page.")
    commit = store._commit

    def near_limit(document, **kwargs):
        size = len(document.model_dump_json(exclude_none=True).encode())
        monkeypatch.setattr("app.conversation.store._MAX_CONVERSATION_BYTES", size - 100)
        commit(document, **kwargs)

    monkeypatch.setattr(store, "_commit", near_limit)
    assert store.finish_turn(turn_id, outcome) == outcome.assistant_text
    saved, = ConversationStore(store.path).turns()
    assert saved.outcome.assistant_text == outcome.assistant_text and saved.outcome.completion.verification is None
    assert saved.settled_calls == list(outcome.settled_calls)


def test_declared_coverage_at_terminal_request(tmp_path):
    with conversation(tmp_path) as (service, model, _):
        model.context_length = 65536
        activate(service, package(tmp_path))
        model.actions = iter([page("core", size=12), ModelResponse.text("Partial."),
                              page("core", 12, report=MOTION), page("core", 4096), page("review"),
                              ModelResponse.text("Animation not inspected."),
                              page("core", report=STATIC), page("core", 4096), page("review"),
                              ModelResponse.text("Static review.")])
        partial = service.run("Read only the first 12 bytes and stop.").completion.verification
        assert len(model.requests) == 2 and partial.has_limitations
        core, examples, library, motion, review = partial.references
        assert core.covered_bytes == core.final_context_bytes == 12 < core.total_bytes
        assert review.requirement == "required" and review.covered_bytes == 0
        assert library.applicability == motion.applicability == "unresolved"
        assert examples.requirement == "optional" and examples.covered_bytes == 0
        expanded = service.run("Consider animation.").completion.verification
        core, _, library, motion, review = expanded.references
        assert core.covered_bytes == core.total_bytes == 6000 and review.covered_bytes == review.total_bytes
        assert library.applicability == "not_applicable" and motion.applicability == "applicable"
        assert motion.covered_bytes == 0 and expanded.has_limitations
        static = service.run("Return to the static review.").completion.verification
        assert not static.has_limitations and not static.has_unresolved_findings
        assert static.references[0].final_context_bytes == 6000 and len(model.requests) == 10
        assert "CORE-" not in static.model_dump_json()
        # A previous scope decision cannot resolve a new turn, even when
        # every required page remains in context.
        undecided = service.run("Report the available guidance without further reads.").completion.verification
        assert undecided.references[0].final_context_bytes == 6000
        assert undecided.references[3].applicability == "unresolved" and undecided.has_limitations
        assert len(model.requests) == 11 and not service.store.turns()[-1].settled_calls
        service.activate_skill("python-clamp")
        assert service.run("Stop here.").completion.verification is None


@pytest.mark.parametrize("case", ["complete", "truncated", "projected", "failed", "unavailable"])
def test_web_terminal_context_and_worker_scope(tmp_path, monkeypatch, case):
    from app.capabilities.web import _worker_result
    url = "https://example.org/fixture.json"
    size = worker.MAX_TEXT + 100 if case == "truncated" else 9000
    body = json.dumps({"fixture": "x"*size}).encode()
    monkeypatch.setattr(worker, "fetch", lambda *a, **kw: (url, body, "application/json"))
    def execute(request, **kwargs):
        if case in {"failed", "unavailable"}:
            reason = "dependencies_unavailable" if case == "unavailable" else "network_unavailable"
            return _worker_result("read", json.dumps({"success": False, "reason": reason}))
        return worker.dispatch(request)
    monkeypatch.setattr("app.capabilities.web.run_web_worker", execute)
    model = Replay([call("web.read", {"url": url}), ModelResponse.text("Finished with the available evidence.")])
    model.supports_openai_context = True
    model.max_response_tokens = 512
    model.count_context_message_tokens = lambda messages: (
        model.context_length + 1 if case == "projected" and "x"*8000 in json.dumps(messages) else 1000)
    prefs = WebSearchSettings()
    config = AgentFeatureConfig(filesystem_stat_enabled=True, web_search_enabled=True,
                                auto_compaction=CompactionConfig(enabled=True))
    runtime = build_agent_runtime(model, config=config, portable_root=tmp_path,
                                  state_directory=tmp_path / "state", web_settings=prefs)
    runtime.set_approval_requester(lambda record: runtime.resolve_approval(record.approval_id, True))
    service = ConversationService(model, ConversationStore(tmp_path / "conversation.json"),
                                  agent_runtime=runtime, portable_root=tmp_path, web_settings=prefs)
    try:
        answer = service.run("Read the fixture document and report what you can establish.")
        summary = answer.completion.verification
        assert len(model.requests) == service._turn_result.inference_requests == 2
        read, = summary.web
        assert summary.has_limitations == (case != "complete")
        assert read.complete_text_in_context == (case == "complete")
        if case in {"failed", "unavailable"}:
            assert read.retrieval == case and read.final_context == "absent"
            assert not read.json_document_validated
        else:
            assert read.retrieval == "page_text" and read.json_document_validated
            assert read.retrieval_truncated == (case == "truncated")
            assert read.final_context == ("excerpt" if case == "projected" else "returned_text")
        assert "fixture.json" not in summary.model_dump_json() and "xxxx" not in summary.model_dump_json()
    finally:
        service.shutdown()


def test_goal_reporting_remains_separate():
    goal = TaskGoal(goal_id="turn-1", objective="Review.", evidence_version=2)
    assert finish_goal(goal, completed=True).state == "reported_unverified"
    assert finish_goal(goal, completed=False).state == "stopped"
