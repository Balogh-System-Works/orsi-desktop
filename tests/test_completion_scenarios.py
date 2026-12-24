"""End-to-end completion behavior. Tools are real unless a fault is injected. The model is scripted.

SCENARIOS maps the thirty reviewed situations to the test that covers each one.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.agent.contracts import AgentRunStatus as Status
from app.inference.engine import InferenceUnavailable
from app.inference.protocol import ModelResponse
from app.runtime.cancellation import CancellationSource
from tests.support.atlas_workload import ANSWER, EXPLICIT, INFERRED, SOURCES, deliver, measure
from tests.test_artifact_verification import pdf, preview
from tests.test_inspection_assessment import assess
from tests.test_t3_inspection_followthrough import SnapshotReplay, inspector
from tests.test_t3_orchestration import call, harness

SCENARIOS = {
    1: "test_atlas_delivery", 2: "test_atlas_delivery", 3: "test_atlas_delivery",
    4: "test_unavailable_tool_is_a_limit_not_a_defect", 5: "test_partly_reviewed_document",
    6: "test_corrupt_document", 7: "test_visual_defect", 8: "test_failed_tests_then_unrelated_work",
    9: "test_one_reminder_runs_the_requested_check", 10: "test_exhaustive_review_finishes_the_remaining_page",
    11: "test_unrequested_check_costs_nothing", 12: "test_explicit_skip", 13: "test_tool_not_offered",
    14: "test_http_404_is_reported", 15: "test_document_replaced_after_review", 16: "test_denied_check",
    17: "test_cancelled_check", 18: "test_duplicate_completion",
    19: "test_completion_integrity.py::test_soft_pressure_preserves_first_delivery",
    20: "test_completion_integrity.py::test_checkpoint_retains_the_spent_reminder",
    21: "test_completion_integrity.py::test_concurrent_review_after_simulated_research",
    22: "test_two_tasks_in_one_workspace",
    23: "test_completion_integrity.py::test_concurrent_review_after_simulated_research",
    24: "test_unsupported_claim_is_contradicted_once", 25: "test_answer_survives_reopening",
    26: "test_unsupported_claim_is_contradicted_once", 27: "test_atlas_delivery",
    28: "test_unrequested_check_costs_nothing", 29: "test_failed_tests_then_unrelated_work",
    30: "test_provider_outage_after_the_answer",
}


def expect(result, model, *, requests, tools, decisions, status=Status.COMPLETED):
    """Status, cost and policy in one place. Each test then checks its own text and files."""
    assert result.status == status, (result.status, result.message, result.partial_text)
    assert result.fulfillment == ("unknown" if status == Status.COMPLETED else result.fulfillment)
    assert (len(model.requests), len(result.settled_calls)) == (requests, tools)
    assert [event.decision for event in result.verification_decisions] == decisions
    if status == Status.COMPLETED:
        assert result.partial_text is None and "Task unfinished" not in result.assistant_text


def document(path, page, key="inspect"):
    return call("project.inspect", dict(kind="document", project_path=str(path), pages=[page]), key)


def write(path, text, key="write"):
    return call("filesystem.write_text", {"path": str(path), "text": text}, key)


@pytest.mark.parametrize("request_text", [EXPLICIT, INFERRED])
def test_atlas_delivery(tmp_path, request_text):
    """The production sequence: build, check, document, commit, retest, answer.

    Before this change the explicit request ended unfinished after 42 model
    requests and 39 tool calls, and its answer was discarded.
    """
    result, model, project = deliver(tmp_path, request_text)
    expect(result, model, requests=22, tools=21, decisions=["accepted"])
    assert result.assistant_text == ANSWER and model.finals == 1
    counts = measure(result, model)
    # Two test and build passes are the model's own plan. Nothing else repeats.
    assert counts["filesystem.write_text"] == len(SOURCES) + 2
    assert (counts["project.inspect"], counts["project.assess"], counts["project.verify"]) == (3, 4, 4)
    seen = {(image["call_id"], image["page"]) for image in result.inspection_evidence.values()
            if image["assessment"] == "no_defect_seen"}
    assert len(seen) == 4
    assert all((project / name).stat().st_size for name in ("manual.pdf", "benchmark.xlsx", "README.md"))


def test_one_reminder_runs_the_requested_check(inspector):
    _, model, _, _, run, approvals, _, _, _, project = inspector(real=True)
    path = project / "manual.pdf"
    path.write_bytes(pdf("Manual", 1))
    model.responses = iter([ModelResponse.text("Early."), document(path, 1), assess("no_defect_seen", "Readable."),
                            ModelResponse.text("The manual is ready and I reviewed its page.")])
    result = run(goal_request="Create manual.pdf. Verify manual.pdf.")
    expect(result, model, requests=4, tools=2, decisions=["retry", "accepted"])
    assert result.assistant_text == "The manual is ready and I reviewed its page." and len(approvals) == 1
    follow_up = model.requests[1][0]
    assert follow_up[-2]["content"] == "Early." and "This is the only reminder." in follow_up[-1]["content"]


def test_exhaustive_review_finishes_the_remaining_page(inspector):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    path = project / "manual.pdf"
    path.write_bytes(pdf())
    model.responses = iter([document(path, 1), assess("no_defect_seen", "Page one."), ModelResponse.text("Done."),
                            document(path, 2, "second"), assess("no_defect_seen", "Page two.", "third"),
                            ModelResponse.text("Both pages are reviewed.")])
    result = run(goal_request="Review every page of manual.pdf.")
    expect(result, model, requests=6, tools=4, decisions=["retry", "accepted"])
    assert "1 of 2 are recorded" in model.requests[3][0][-1]["content"]
    assert result.assistant_text == "Both pages are reviewed."


def test_partly_reviewed_document(inspector):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    path = project / "manual.pdf"
    path.write_bytes(pdf())
    model.responses = iter([document(path, 1), assess("no_defect_seen", "Page one."), ModelResponse.text("Saved.")])
    result = run(goal_request="Create manual.pdf.")
    expect(result, model, requests=3, tools=2, decisions=["qualified"])
    assert result.assistant_text == ("Saved.\n\n**Verification notes**\n"
                                     "- manual.pdf: 1 of 2 pages were visually reviewed.")


def test_unavailable_tool_is_a_limit_not_a_defect(inspector, monkeypatch):
    _, model, tool, _, run, _, _, _, _, project = inspector()
    path = project / "book.xlsx"
    path.write_bytes(b"synthetic")
    monkeypatch.setattr(tool, "execute", lambda arguments, context: dict(
        passed=False, failure_kind="office_renderer_unavailable", inspection_complete=False))
    model.responses = iter([document(path, 1), ModelResponse.text("The workbook is saved.")])
    result = run(goal_request="Create book.xlsx. Verify book.xlsx.")
    expect(result, model, requests=2, tools=1, decisions=["qualified"])
    assert result.assistant_text.startswith("The workbook is saved.\n\n**Verification notes**")
    assert "renderer was unavailable" in result.assistant_text and "Failed checks" not in result.assistant_text
    assert result.verification_decisions[0].causes == ("missing_capability",)


def test_corrupt_document(inspector):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    path = project / "manual.pdf"
    path.write_bytes(b"%PDF-1.4\nnot a document")
    model.responses = iter([document(path, 1), ModelResponse.text("The manual is ready.")])
    result = run(goal_request="Create manual.pdf.")
    expect(result, model, requests=2, tools=1, decisions=["qualified"])
    assert result.assistant_text.startswith("**Failed checks**\n- manual.pdf: the file could not be opened")
    assert result.assistant_text.endswith("The manual is ready.")
    assert path.read_bytes().startswith(b"%PDF-1.4\nnot")


def test_visual_defect(inspector):
    _, model, _, args, run, *_ = inspector()
    model.responses = iter([call("project.inspect", args), assess("defect", "The heading is clipped."),
                            ModelResponse.text("Looks great.")])
    result = run(goal_request="Create a website. Check it visually.")
    expect(result, model, requests=3, tools=2, decisions=["qualified"])
    assert result.assistant_text == ("**Failed checks**\n- UI: the visual review recorded a defect.\n\nLooks great.")
    assert result.completion.verification.has_unresolved_findings


def test_failed_tests_then_unrelated_work(tmp_path):
    def agent(project):
        model = SnapshotReplay([
            write(project / "app.py", "value = 41", "source"),
            call("project.verify", dict(kind="test", project_path=str(project), executable="python",
                 arguments=["-B", "-c", "import runpy; assert runpy.run_path('app.py')['value'] == 42"]), "test"),
            write(project / "README.md", "Notes.", "readme"),
            call("shell.run", {"workdir": str(project), "command": "Get-ChildItem -Name"}, "listing"),
            ModelResponse.text("All tests passed.")])
        return model
    result, model, project = deliver(tmp_path, "Create app.py. Run the tests.", agent=agent)
    expect(result, model, requests=5, tools=4, decisions=["qualified"])
    assert result.assistant_text == ("**Failed checks**\n- Tests: the last recorded check failed with exit code 1.\n\n"
                                     "All tests passed.")
    assert (project / "README.md").read_text() == "Notes." and result.verification_decisions[0].causes == ("finding",)


def test_unrequested_check_costs_nothing(inspector):
    _, model, _, _, run, approvals, _, _, _, project = inspector()
    model.responses = iter([write(project / "index.html", "<h1>Hello</h1>"), ModelResponse.text("The page is ready.")])
    result = run(goal_request="Create a web page.")
    expect(result, model, requests=2, tools=1, decisions=["accepted"])
    assert result.assistant_text == "The page is ready." and len(approvals) == 1


def test_explicit_skip(inspector):
    _, model, _, _, run, approvals, *_ = inspector()
    model.responses = iter([ModelResponse.text("Skipped as requested.")])
    result = run(goal_request="Review the workbook. Skip verification.")
    expect(result, model, requests=1, tools=0, decisions=["accepted"])
    assert result.assistant_text == "Skipped as requested." and not approvals


def test_tool_not_offered(inspector):
    _, model, _, _, run, *_ = inspector()
    model.responses = iter([ModelResponse.text("Verified everything.")])
    result = run(goal_request="Verify report.pdf", capability_names={"filesystem.stat"})
    expect(result, model, requests=1, tools=0, decisions=["qualified"])
    assert result.assistant_text.endswith("- report.pdf: no check result was recorded.")


def test_http_404_is_reported(inspector):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    model.responses = iter([call("project.inspect", preview(project, "missing.html")),
                            ModelResponse.text("The site works."), ModelResponse.text("The page is missing.")])
    result = run(goal_request="Check the website in the browser.")
    expect(result, model, requests=3, tools=1, decisions=["retry", "qualified"])
    assert result.assistant_text.startswith("The page is missing.") and "HTTP 404" in result.assistant_text


def test_document_replaced_after_review(inspector):
    """A replacement is caught by the file itself, whatever performed it."""
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    path = project / "manual.pdf"
    path.write_bytes(pdf("First", 1))
    def replaced(messages):
        path.write_bytes(pdf("Second revision", 1))
        return ModelResponse.text("The manual is ready.")
    model.responses = iter([document(path, 1), assess("no_defect_seen", "Readable."), replaced])
    result = run(goal_request="Create manual.pdf.")
    expect(result, model, requests=3, tools=2, decisions=["qualified"])
    assert result.assistant_text.endswith("- manual.pdf: changed after its last check.")


def test_denied_check(inspector):
    _, model, _, args, run, approvals, executions, *_ = inspector(allow=False)
    model.responses = iter([call("project.inspect", args), ModelResponse.text("You declined the check.")])
    result = run(goal_request="Create a page. Check it in the browser.")
    expect(result, model, requests=2, tools=1, decisions=["qualified"])
    assert "UI: not verified by the last attempt because the check was not permitted." in result.assistant_text
    assert len(approvals) == 1 and not executions


def test_cancelled_check(inspector, monkeypatch):
    _, model, _, args, run, _, _, _, _, project = inspector()
    control = CancellationSource()
    model.responses = iter([write(project / "kept.txt", "kept"), call("project.inspect", args)])
    def settled(item):
        if item.call.capability == "project.inspect":
            control.cancel()
    result = run(goal_request="Create kept.txt. Check the page in the browser.", cancellation=control.token,
                 settled_observer=settled)
    expect(result, model, requests=2, tools=2, decisions=[], status=Status.CANCELLED)
    assert result.assistant_text is None and (project / "kept.txt").read_text() == "kept"


def test_duplicate_completion(inspector):
    _, model, _, _, run, approvals, _, _, _, project = inspector()
    model.responses = iter([write(project / "a.txt", "once"), ModelResponse.text("Saved.")])
    first = run(goal_request="Create a.txt.")
    assert run(goal_request="Create a.txt.") == first
    expect(first, model, requests=2, tools=1, decisions=["accepted"])
    assert len(approvals) == 1


def test_unsupported_claim_is_contradicted_once(inspector):
    _, model, _, _, run, approvals, _, _, _, project = inspector()
    path = project / "new.html"
    model.responses = iter([write(path, "hello"), *[ModelResponse.text("Done. I verified it.")] * 9])
    result = run(goal_request="Create a web page. Check it in the browser.")
    expect(result, model, requests=3, tools=1, decisions=["retry", "qualified"])
    assert result.assistant_text == ("Done. I verified it.\n\n**Verification notes**\n"
                                     "- UI: no check result was recorded.")
    assert len(approvals) == 1 and path.read_text() == "hello"


@pytest.mark.parametrize("wrote_since", [False, True])
def test_provider_outage_after_the_answer(inspector, wrote_since):
    """The answer is finished work. Only a later change makes it an outdated draft."""
    _, model, _, _, run, _, _, _, _, project = inspector()
    def outage(messages):
        raise InferenceUnavailable("offline")
    later = [write(project / "b.txt", "later", "later")] if wrote_since else []
    model.responses = iter([write(project / "a.html", "saved"), ModelResponse.text("The page is ready."), *later,
                            *[outage] * 9])
    result = run(goal_request="Create a page. Check it in the browser.")
    if wrote_since:
        assert result.status == Status.MODEL_UNAVAILABLE and result.partial_text == "The page is ready."
        assert (project / "b.txt").read_text() == "later"
    else:
        assert result.status == Status.COMPLETED and result.assistant_text.startswith("The page is ready.")
        assert "no check result was recorded" in result.assistant_text
        assert [event.decision for event in result.verification_decisions] == ["retry", "qualified"]
    assert (project / "a.html").read_text() == "saved"


def test_two_tasks_in_one_workspace(tmp_path):
    """Another task's edit is noticed in a shared document. Its receipts and notes stay separate."""
    from app.agent.bootstrap import build_agent_runtime
    from app.settings.agent import AgentFeatureConfig
    for name in ("shared.pdf", "quiet.pdf"):
        (tmp_path / name).write_bytes(pdf("First", 1))
    reviewed, replaced = Barrier(3, timeout=60), Barrier(3, timeout=60)
    config = AgentFeatureConfig(filesystem_stat_enabled=True, project_inspect_enabled=True)
    runtimes = []

    def open_task(name):
        def finish(messages):
            reviewed.wait()
            replaced.wait()
            return ModelResponse.text(f"{name} is ready.")
        model = SnapshotReplay([document(tmp_path / name, 1), assess("no_defect_seen", "Readable."), finish])
        model.supports_native_attachment_tools = True
        runtime = build_agent_runtime(model, config=config, portable_root=tmp_path, state_directory=tmp_path / "state",
                                      workstation_agent=runtimes[0] if runtimes else None)
        runtime.set_tool_approval_required(False)
        runtimes.append(runtime)
        return lambda: (runtime.run([{"role": "user", "content": f"Create {name}."}], session_id=name.split(".")[0],
            turn_id="turn-1", portable_root=tmp_path, allowed_read_roots=(tmp_path,)), model)

    try:
        tasks = [open_task("shared.pdf"), open_task("quiet.pdf")]
        with ThreadPoolExecutor(2) as pool:
            running = [pool.submit(task) for task in tasks]
            reviewed.wait()
            (tmp_path / "shared.pdf").write_bytes(pdf("Another task", 1))
            replaced.wait()
            (shared, one), (quiet, two) = [future.result(timeout=90) for future in running]
    finally:
        for runtime in reversed(runtimes):
            runtime.shutdown()
    expect(shared, one, requests=3, tools=2, decisions=["qualified"])
    expect(quiet, two, requests=3, tools=2, decisions=["accepted"])
    assert "changed after its last check" in shared.assistant_text and quiet.assistant_text == "quiet.pdf is ready."


def test_answer_survives_reopening(harness):
    make, _, project, *_ = harness
    path = project / "app.py"
    service, _, model = make([write(path, "x = 42"), ModelResponse.text("Use app.py for the example.")])
    answer = service.run("Create a Python module in " + str(project) + ". Run the tests.")
    assert len(model.requests) == 2 and path.read_text() == "x = 42"
    assert answer == "Use app.py for the example.\n\n**Verification notes**\n- Tests: no check result was recorded."
    outcome = service.store.turns()[-1].outcome
    assert outcome.status == Status.COMPLETED and outcome.fulfillment == "unknown"
    service.shutdown()
    reopened, *_ = make([])
    messages = reopened.store.agent_messages(openai_replay=True, preserve_unfinished=True)
    assert sum(m.get("content") == answer for m in messages) == 1
    assert not any("Unresolved historical work" in str(m.get("content")) for m in messages)
