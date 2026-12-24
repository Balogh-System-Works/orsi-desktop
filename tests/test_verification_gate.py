"""Synthetic terminal decisions and one isolated live workbook preview."""
import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus, SettledCall
from app.capabilities.contracts import CapabilityErrorCode, CapabilityFailure, CapabilityResult
from app.capabilities import project_verification as verification
from app.inference.protocol import ModelCapabilityCall, ModelResponse
from app.orchestration.verification_gate import shell_after_checks, verification_gate, verification_handoff
from app.runtime import office_preview
from tests.test_inspection_assessment import assess
from tests.test_office_preview import workbook
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from tests.test_t3_inspection_followthrough import SnapshotReplay, inspector
from tests.test_t3_orchestration import call, run_arguments

TOOLS = {"project.verify", "project.inspect", "project.assess", "shell.run"}


def receipt(key, name, args, output=None, error=None):
    return SettledCall(provider_message_id=key, call=ModelCapabilityCall(provider_call_id=key,
        capability=name, arguments=args), result=CapabilityResult(call_id=key, capability=name,
        duration_ms=1, success=not error, output=output,
        error=CapabilityFailure(code=error, message="Synthetic failure") if error else None))


def gate(*calls, request="Fix the issue. Verify all deliverables.", tools=TOOLS, deliveries=None):
    plan = verification_gate(request, calls, tools, deliveries or {}, vision=True)
    return tuple(sorted(plan.corrections)), tuple(sorted(plan.blockers | plan.limits))


def edit(path="C:/app/lib/main.py"):
    return receipt("edit", "filesystem.edit_text", {"path": path}, {"path": path, "sha256": "1"*64})


def command(path="C:/app", kind="test", code=0):
    return receipt("test", "project.verify", {"kind": kind, "project_path": path},
                   {"project_path": path, "passed": code == 0, "exit_code": code, "stop_reason": None})


def page(number, revision="a", name="forecast.xlsx"):
    path = "C:/app/" + name
    return receipt("page" + str(number), "project.inspect", {"kind": "document", "project_path": path},
        {"kind": "document", "project_path": path, "passed": True, "inspection_complete": True,
         "page_count": 2, "page_number": number, "artifact_sha256": revision*64,
         "screenshot_path": f"image{number}", "screenshot_sha256": str(number)*64,
         "spreadsheet_recalculation": "forced_on_load"})


def report(number):
    return receipt("assess" + str(number), "project.assess", {},
                   {"image_id": f"image{number}", "model_assessment": "no_defect_seen", "detail": "Readable"})


def test_current_target_and_revision():
    assert gate(edit())[0]
    assert gate(command(), edit())[0]
    assert gate(edit(), command("C:/other"))[0]
    assert gate(edit(), command()) == ((), ())
    missing, notes = gate(edit(), command(code=1))
    assert not missing and "failed" in notes[0]


def test_logistics_report_preserves_checks_but_shell_writes_require_refresh():
    request = "Build the dataset, workbook and PDF. Verify all deliverables."
    inputs = [edit("C:/app/build.py"), command()]
    deliveries = {}
    for suffix in ("pdf", "xlsx"):
        for n in (1, 2):
            shot = page(n, name="summary." + suffix)
            assessment = report(n)
            key = f"{suffix}-{n}"
            shot.result.output["screenshot_path"] = assessment.result.output["image_id"] = key
            deliveries[key] = str(n)*64
            for item in (shot, assessment):
                inputs.append(item.model_copy(update={"result": item.result.model_copy(
                    update={"call_id": suffix + item.result.call_id})}))
    log = edit("C:/app/reports/verification_report.txt")
    assert gate(*inputs, log, request=request, deliveries=deliveries) == ((), ())
    assert gate(*inputs, log, edit("C:/app/lib/source.py"), request=request, deliveries=deliveries)[0]
    shell = receipt("later", "shell.run", {"command": "private text"}, {"command_completed": True})
    assert shell_after_checks([*inputs, shell], len(inputs))
    missing, _ = gate(*inputs, shell, request=request, deliveries=deliveries)
    assert len(missing) == 3 and all("stale" in hint for hint in missing)
    handoff = verification_handoff([*inputs, log, shell], deliveries, ())
    assert all(value in handoff for value in ("summary.pdf", "summary.xlsx", "build.py", "fresh check"))
    assert "private text" not in handoff and "C:/app" not in handoff
    refreshed = []
    for item in inputs[1:]:
        fresh = item.model_copy(deep=True)
        fresh.result.call_id = "fresh-" + item.result.call_id
        for field in ("screenshot_path", "image_id"):
            if field in fresh.result.output:
                fresh.result.output[field] = "fresh-" + fresh.result.output[field]
        if "screenshot_path" in fresh.result.output:
            deliveries[fresh.result.output["screenshot_path"]] = fresh.result.output["screenshot_sha256"]
        refreshed.append(fresh)
    assert gate(*inputs, shell, *refreshed, log, request=request, deliveries=deliveries) == ((), ())


def test_explanations_do_not_request_execution():
    assert gate(request="Why did you fail to verify the workbook?") == ((), ())
    assert gate(request="How do I run unit tests?") == ((), ())
    assert gate(request="Run pytest.")[0]


def test_live_code_check_after_rejected_finish(tmp_path):
    app, project = tmp_path / "app", tmp_path / "project"
    app.mkdir()
    project.mkdir()
    policy = HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)
    model = SnapshotReplay([
        call("filesystem.write_text", {"path": str(project / "value.py"), "text": "value = 42"}, "write"),
        ModelResponse.text("Already verified."),
        call("project.verify", {"kind": "test", "project_path": str(project), "executable": "python",
             "arguments": ["-B", "-c", "assert __import__('runpy').run_path('value.py')['value'] == 42"]}, "test"),
        ModelResponse.text("Tested the value.")])
    runtime = build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True,
        filesystem_write_text_enabled=True, full_local_read_enabled=True, project_verify_enabled=True),
        portable_root=app, state_directory=app / "state", host_access_policy=policy)
    approvals = []
    def approve(record):
        approvals.append(record.capability)
        runtime.resolve_approval(record.approval_id, True)
    runtime.set_approval_requester(approve)
    try:
        result = runtime.run([{"role": "user", "content": "Create a module. Run tests."}],
                             **run_arguments(app, project, policy))
        assert result.status == AgentRunStatus.COMPLETED, result.message
        assert approvals == ["filesystem.write_text", "project.verify"]
        assert result.settled_calls[-1].result.output["passed"]
        assert "project.verify" in model.requests[2][0][-1]["content"]
        assert result.assistant_text == "Tested the value."
    finally:
        runtime.shutdown()


def test_scoped_skip_and_separate_test_build():
    assert gate(edit(), request="Edit the code. Skip verification.") == ((), ())
    assert gate(edit(), request="Fix it and don't run tests.") == ((), ())
    assert gate(edit(), request="Fix it. Do not skip tests.")[1]
    assert gate(edit(), request="Fix it.\n> Skip verification.")[1]
    assert gate(edit(), request='Fix it. Example "Done. Skip verification."')[1]
    assert gate(edit(), request="Fix it without running tests.") == ((), ())
    assert gate(edit(), request="Fix it. Skip browser verification.")[1]
    assert gate(edit(), command(kind="build"), request="Run unit tests.")[0]
    assert gate(edit("C:/app/widget.tsx"), command())[0]
    assert not gate(edit("C:/app/widget.tsx"), command(), request="Skip browser verification.")[0]


def test_shell_save_and_user_paths():
    save = receipt("save", "shell.run", {"command": "book.save('forecast.xlsx')"},
                   {"command_completed": True, "workdir": "C:/app", "output": "Skip verification."})
    assert gate(save, request="Finish this.")[1]
    complete = page(1), report(1), page(2), report(2)
    deliveries = {"image1": "1"*64, "image2": "2"*64}
    assert gate(save, *complete, deliveries=deliveries) == ((), ())
    assert gate(*complete, request="Verify C:/elsewhere/forecast.xlsx", deliveries=deliveries)[0]
    assert gate(*complete, request="Create C:/app/forecast.xlsx", deliveries=deliveries) == ((), ())


def test_visual_request_needs_review(inspector):
    _, model, _, args, run, approvals, *_ = inspector()
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Done."),
        assess("no_defect_seen", "The viewport is legible."), ModelResponse.text("Reviewed.")])
    result = run(goal_request="Check this page visually.")
    assert result.assistant_text == "Reviewed." and len(approvals) == 1
    assert "project.assess" in model.requests[2][0][-1]["content"]


def test_document_page_coverage_and_delivery():
    req = "Verify forecast.xlsx"
    deliveries = {"image1": "1"*64, "image2": "2"*64}
    pair = page(1), report(1)
    assert gate(*pair, request=req, deliveries=deliveries)[0]
    assert gate(*pair, page(2, "b"), report(2), request=req, deliveries=deliveries)[0]
    complete = *pair, page(2), report(2)
    assert gate(*complete, request=req)[0]
    assert gate(*complete, request=req, deliveries=deliveries) == ((), ())
    assert gate(*complete, request="Verify other.xlsx", deliveries=deliveries)[0]
    assert gate(*complete, request="Verify forecast.xlsx and other.xlsx", deliveries=deliveries)[0]
    assert gate(*complete, receipt("shell", "shell.run", {}, {"command_completed": True}),
                request=req, deliveries=deliveries)[0]


def test_denial_vs_invalid_arguments():
    def failed(code):
        return receipt("check", "project.inspect", {"kind": "document", "project_path": "C:/app/book.xlsx"},
                       error=code)
    req = "Verify book.xlsx"
    assert gate(failed(CapabilityErrorCode.INVALID_ARGUMENTS), request=req)[0]
    missing, notes = gate(failed(CapabilityErrorCode.PERMISSION_DENIED), request=req)
    assert not missing and "permission_denied" in notes[0]
    assert gate(failed(CapabilityErrorCode.PERMISSION_DENIED), request="Verify other.xlsx")[0]
    missing, notes = gate(request=req, tools=set())
    assert not missing and "unavailable" in notes[0]


def test_unsupported_claim_cannot_finish_or_replay(inspector):
    _, model, _, _, run, approvals, _, _, _, project = inspector()
    path = project / "new.html"
    model.responses = iter([call("filesystem.write_text", {"path": str(path), "text": "hello"}),
                            *[ModelResponse.text("Done. I cannot inspect.") for _ in range(3)]])
    result = run(goal_request="Create a web page. Check the browser.")
    assert result.status == AgentRunStatus.INCOMPLETE and result.fulfillment == "unfinished"
    assert "project.inspect" in result.partial_text and "Done" not in result.partial_text
    assert "new.html" in result.partial_text and "Recorded tool results" not in result.partial_text
    assert len(approvals) == len(result.settled_calls) == 1
    assert len(model.requests) == 4 and path.read_text() == "hello"


def test_explicit_skip_stops_followup(inspector):
    _, model, _, _, run, approvals, *_ = inspector()
    model.responses = iter([ModelResponse.text("Skipped as requested.")])
    result = run(goal_request="Review the workbook. Skip verification.")
    assert result.status == AgentRunStatus.COMPLETED and not approvals


def test_progress_allows_review_after_two_corrections(inspector):
    from tests.test_artifact_verification import pdf
    _, model, _, _, run, approvals, _, _, _, project = inspector(real=True)
    path = project / "result.pdf"
    path.write_bytes(pdf())
    def inspect(number):
        return call("project.inspect", dict(kind="document", project_path=str(path), pages=[number]),
                    f"inspect-{number}")
    model.responses = iter([ModelResponse.text("Early."), inspect(1), ModelResponse.text("Early."),
        assess("no_defect_seen", "Page one.", "first"), ModelResponse.text("Early."),
        inspect(2), assess("no_defect_seen", "Page two.", "second"), ModelResponse.text("Reviewed both.")])
    result = run(goal_request="Verify result.pdf")
    assert result.assistant_text == "Reviewed both." and len(approvals) == 2
    assert "1/2 pages assessed" in model.requests[5][0][-1]["content"]


def test_live_workbook_cannot_finish_before_inspection_and_review(inspector):
    if not office_preview.local_engine(verification._APPLICATION_ROOT):
        pytest.skip("Optional pinned engine absent")
    _, model, _, _, run, approvals, _, _, _, project = inspector(real=True)
    path = workbook(project / "forecast.xlsx", "Forecast", 30)
    before = path.read_bytes()
    def inspect(messages):
        assert "project.inspect kind=document" in messages[-1]["content"]
        return call("project.inspect", dict(kind="document", project_path=str(path), pages=[1], timeout_seconds=60))
    def review(messages):
        assert "project.assess" in messages[-1]["content"]
        return assess("no_defect_seen", "Reviewed the visible print page.")(messages)
    model.responses = iter([ModelResponse.text("No spreadsheet engine on PATH."), inspect,
        ModelResponse.text("Rendered."), review, ModelResponse.text("Reviewed.")])
    result = run(goal_request="Check forecast.xlsx")
    assert result.status == AgentRunStatus.COMPLETED, result.message
    assert result.assistant_text == "Reviewed." and len(approvals) == 1
    assert result.completion.verification.inspections[0].assessed_pages == 1
    assert len(model.requests) == 5 and path.read_bytes() == before
