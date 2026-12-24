"""Cost and delivery regressions. All model replies and deliverables are synthetic."""
import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.capabilities.contracts import CapabilityErrorCode
from app.inference.protocol import ModelResponse
from app.orchestration.verification_gate import VerificationProgress, verification_gate
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from tests.test_artifact_verification import pdf, preview
from tests.test_inspection_assessment import assess
from tests.test_t3_inspection_followthrough import SnapshotReplay, inspector
from tests.test_t3_orchestration import call, harness, run_arguments
from tests.test_verification_gate import TOOLS, command, edit, page, receipt, report


def test_mixed_delivery_after_shell_and_report_keeps_first_answer(tmp_path):
    """Real PDF and Chromium inspections, shell listing, test, build and final report."""
    app, project = tmp_path / "app", tmp_path / "project"
    app.mkdir()
    project.mkdir()
    manual = project / "manual.pdf"
    manual.write_bytes(pdf("Manual", 1))
    original = manual.read_bytes()
    policy = HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)
    config = AgentFeatureConfig(filesystem_stat_enabled=True, filesystem_write_text_enabled=True,
        full_local_read_enabled=True, project_verify_enabled=True, project_inspect_enabled=True,
        shell_run_enabled=True)

    def write(name, text):
        return call("filesystem.write_text", {"path": str(project / name), "text": text}, name)

    def command(kind):
        return call("project.verify", dict(kind=kind, project_path=str(project), executable="python",
            arguments=["-B", "-c", "from pathlib import Path; assert Path('index.html').is_file()"]), kind)

    answer = "Open index.html to start. The user guide is manual.pdf."
    replies = [write("index.html", '<link rel="icon" href="data:,"><h1>Atlas</h1>'),
        call("project.inspect", dict(kind="document", project_path=str(manual), pages=[1]), "pdf"),
        assess("no_defect_seen", "Readable.", "page"),
        call("project.inspect", dict(preview(project), steps=[dict(action="text", target="h1", value="Atlas")]), "ui"),
        assess("no_defect_seen", "Visible.", "screen"),
        call("shell.run", {"workdir": str(project), "command": "Get-ChildItem -Name"}, "listing"),
        command("test"), command("build"), write("TEST_REPORT.md", "Results recorded."),
        ModelResponse.text(answer)]
    model = SnapshotReplay([*replies, ModelResponse.text("Retry one."), ModelResponse.text("Retry two.")])
    model.supports_native_attachment_tools = True
    runtime = build_agent_runtime(model, config=config, portable_root=app, state_directory=app / "state",
                                  host_access_policy=policy)
    runtime.set_approval_requester(lambda record: runtime.resolve_approval(record.approval_id, True))
    messages = [{"role": "user", "content": "Create a web app and a PDF manual. Run tests and run the build."}]
    try:
        result = runtime.run(messages, **run_arguments(app, project, policy))
        assert len(result.settled_calls) == 9 and all(item.result.success for item in result.settled_calls)
        assert all(item.result.output["passed"] for item in result.settled_calls
                   if item.call.capability in {"project.inspect", "project.verify"})
        assert (project / "TEST_REPORT.md").is_file() and manual.read_bytes() == original
        assert result.status == AgentRunStatus.COMPLETED, (result.status, result.message, len(model.requests))
        assert result.fulfillment == "unknown" and answer in result.assistant_text
        assert "PDF" in result.assistant_text and "UI" in result.assistant_text
        assert "project.inspect" not in result.assistant_text
        assert all(v.stale for v in result.completion.verification.inspections)
        assert result.verification_decisions[-1].decision == "qualified"
        assert runtime.run(messages, **run_arguments(app, project, policy)) == result
        assert len(model.requests) == len(replies)
    finally:
        runtime.shutdown()


def decide(request, *calls, deliveries=None):
    plan = verification_gate(request, calls, TOOLS, deliveries or {}, vision=True)
    return VerificationProgress().decide(plan, len(calls)), plan


def test_atlas_receipts_do_not_promote_a_late_listing_to_a_failed_check():
    manual = page(1, name="manual.pdf")
    book = page(2, name="benchmark.xlsx")
    ui = receipt("ui", "project.inspect", {"kind": "browser", "project_path": "C:/app"},
                 {"passed": True, "inspection_complete": True, "project_path": "C:/app"})
    listing = receipt("listing", "shell.run", {"command": "private"}, {"command_completed": True})
    build = command(kind="build")
    build.result.call_id = "build"
    log = edit("C:/app/TEST_REPORT.md")
    log.result.call_id = "log"
    decision, plan = decide("Create a PDF, workbook and web app. Run tests and run the build.",
                            edit("C:/app/styles.css"), manual, book, ui, listing, command(), build, log)
    assert decision == "qualified" and plan.causes == {"stale"}
    assert len(plan.limits) == 3 and not plan.progress
    answer = plan.qualify("Use the demo account.")
    assert all(label in answer for label in ("PDF", "XLSX", "UI", "Use the demo account."))
    assert "private" not in answer and "C:/app" not in answer


@pytest.mark.parametrize("request_text", [
    "Create a PDF and run tests.", "Run tests, create a PDF.",
    "Create a PDF and run the build.", "Create a PDF. Verify the browser.",
])
def test_unrelated_explicit_check_does_not_require_pdf_review(request_text):
    decision, plan = decide(request_text)
    assert decision == "retry" and len(plan.corrections) == 1
    assert "PDF" not in next(iter(plan.corrections))
    assert len(plan.limits) == 1 and "PDF" in next(iter(plan.limits))


@pytest.mark.parametrize("request_text", [
    "Create a PDF. Verify it.", "Verify the PDF.", "Create a PDF. Review every page.",
    "Create a PDF. All checks must pass.", "Create a PDF. Verification is mandatory.",
])
def test_requested_review_remains_required(request_text):
    decision, plan = decide(request_text, page(1, name="draft.pdf"))
    assert decision == "retry" and not plan.limits and plan.progress


def test_partial_review_discloses_coverage_without_reopening():
    decision, plan = decide("Create forecast.xlsx.", page(1), report(1), deliveries={"image1": "1"*64})
    assert decision == "qualified" and not plan.progress
    assert "1/2" in plan.qualify("Forecast saved.")


def test_failed_command_cannot_be_qualified_by_an_unrelated_missing_check():
    decision, plan = decide("Create a PDF and fix the code.", edit(), command(code=1))
    assert decision == "blocked" and plan.causes == {"finding"}
    assert plan.blockers and plan.limits


def test_denial_is_terminal_without_retry():
    denial = receipt("denied", "project.inspect", {"kind": "document", "project_path": "C:/app/file.pdf"},
                     error=CapabilityErrorCode.PERMISSION_DENIED)
    decision, plan = decide("Make a PDF.", denial)
    assert decision == "blocked" and not plan.progress and "denied" in plan.causes


def test_inferred_ui_check_cannot_hide_observed_defect(inspector):
    _, model, _, args, run, *_ = inspector()
    model.responses = iter([call("project.inspect", args), assess("defect", "Missing text."),
                            ModelResponse.text("Looks great.")])
    result = run(goal_request="Create a website.")
    assert result.fulfillment == "unfinished" and "defect" in result.partial_text
    assert result.assistant_text is None and len(model.requests) == 3


def test_qualified_answer_survives_history_once(harness):
    make, _, project, *_ = harness
    path = project / "app.py"
    service, _, model = make([call("filesystem.write_text", {"path": str(path), "text": "x = 42"}),
                               ModelResponse.text("Use app.py for the example.")])
    answer = service.run("Create a Python module in " + str(project))
    assert len(model.requests) == 2 and path.read_text() == "x = 42"
    assert answer.startswith("**Verification limits**") and "Use app.py" in answer
    outcome = service.store.turns()[-1].outcome
    assert outcome.status == AgentRunStatus.COMPLETED and outcome.fulfillment == "unknown"
    assert outcome.completion.verification.has_limitations
    service.shutdown()
    reopened, *_ = make([])
    messages = reopened.store.agent_messages(openai_replay=True, preserve_unfinished=True)
    assert sum(m.get("content") == answer for m in messages) == 1
    assert not any("Unresolved historical work" in str(m.get("content")) for m in messages)


def test_stale_failure_is_disclosed_without_claiming_a_current_failure():
    listing = receipt("listing", "shell.run", {"command": "private"}, {"command_completed": True})
    decision, plan = decide("Fix the issue.", edit(), command(code=1), listing)
    assert decision == "qualified" and plan.causes == {"stale", "finding"}
    assert "found a problem" in plan.qualify("Changes saved.")
    assert "remains unverified" in plan.qualify("Changes saved.")
