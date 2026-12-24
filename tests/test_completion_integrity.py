"""Terminal decisions use actual settled receipts, never the proposed answer."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.inference.protocol import ModelResponse
from app.settings.agent import AgentFeatureConfig
from tests.test_artifact_verification import pdf, preview
from tests.test_inspection_assessment import assess
from tests.test_t3_orchestration import call
from tests.test_t3_inspection_followthrough import SnapshotReplay, inspector
from tests.test_verification_gate import gate, page, receipt, report


def test_earlier_page_defect_survives_clean_last_page():
    first = report(1)
    first.result.output["model_assessment"] = "defect"
    _, notes = gate(page(1), first, page(2), report(2), request="Verify forecast.xlsx",
                    deliveries={"image1": "1"*64, "image2": "2"*64})
    assert any("defect" in note for note in notes)


def browser(key, **output):
    args = {"kind": "browser", "project_path": "C:/app", "url": "http://127.0.0.1:8000/"}
    return receipt(key, "project.inspect", args, {"project_path": "C:/app", **output})


def test_new_404_cannot_reuse_old_browser_success():
    good = browser("good", passed=True, inspection_complete=True, evidence_version=2,
                   checks=[{"action": "visible", "passed": True}])
    failed = browser("bad", passed=False, inspection_complete=False,
                     failure_kind="preview_http_error", http_status=404)
    missing, _ = gate(good, failed, request="Check the website")
    assert missing and "404" in missing[0]
    assert gate(failed, good, request="Check the website") == ((), ())


def test_disabled_inspection_cannot_publish_claim(inspector):
    _, model, _, _, run, *_ = inspector()
    model.responses = iter([ModelResponse.text("Verified everything.")])
    result = run(goal_request="Verify report.pdf", capability_names={"filesystem.stat"})
    assert result.status == AgentRunStatus.INCOMPLETE
    assert result.assistant_text is None and "unavailable" in result.partial_text


def test_missing_browser_does_not_request_identical_retry():
    failed = browser("bad", passed=False, inspection_complete=False, failure_kind="browser_driver_missing")
    missing, notes = gate(failed, request="Check the website")
    assert notes and not missing


def test_inconsistent_page_totals_do_not_certify_coverage():
    first = page(1)
    first.result.output["page_count"] = 3
    assert gate(first, report(1), page(2), report(2), request="Verify forecast.xlsx",
                deliveries={"image1": "1"*64, "image2": "2"*64}) != ((), ())


def test_replacement_during_final_answer_requires_fresh_pdf(inspector):
    _, model, _, _, run, approvals, _, _, _, project = inspector(real=True)
    path = project / "final.pdf"
    path.write_bytes(pdf("First", 1))
    args = dict(kind="document", project_path=str(path), pages=[1])

    def replace_before_commit(messages):
        path.write_bytes(pdf("Second revision", 1))
        return ModelResponse.text("Old review.")

    model.responses = iter([call("project.inspect", args), assess("no_defect_seen", "First"),
                            replace_before_commit, call("project.inspect", args, "fresh"),
                            assess("no_defect_seen", "Second", "second"), ModelResponse.text("Rechecked.")])
    result = run(goal_request="Verify final.pdf")
    assert result.assistant_text == "Rechecked." and len(approvals) == 2
    assert [event.decision for event in result.verification_decisions] == ["retry", "accepted"]
    assert result.verification_decisions[0].causes == ("inconsistent",)
    assert run(goal_request="Verify final.pdf") == result and len(approvals) == 2


def test_preview_recovery_after_idle(inspector):
    import os
    from time import sleep

    _, model, _, _, run, approvals, _, _, _, project = inspector(real=True)
    path = project / "index.html"
    original = path.read_bytes()

    def after_idle(messages):
        sleep(60 if os.environ.get("ORSI_TEST_IDLE_MINUTE") == "1" else 0)
        return ModelResponse.text("Verified.")

    def repair(messages):
        assert "404" in messages[-1]["content"]
        return call("project.inspect", dict(preview(project), steps=[
            dict(action="text", target="h1", value="Preview ready")]), "fresh")

    model.responses = iter([call("project.inspect", preview(project, "missing.html")), after_idle, repair,
                            assess("no_defect_seen", "Reviewed."), ModelResponse.text("Rechecked.")])
    result = run(goal_request="Check the website visually.")
    assert result.assistant_text == "Rechecked." and len(approvals) == 2
    assert result.verification_decisions[0].causes == ("preview_not_found",)
    assert path.read_bytes() == original


@pytest.mark.parametrize("workers,minutes", [(1, 1), (2, 5), (4, 15), (6, 30), (10, 60)])
def test_concurrent_review_after_simulated_research(tmp_path, workers, minutes):
    """Reuse provider IDs and basenames across independent workstation sessions."""
    barrier = Barrier(workers, timeout=40)
    sessions = []
    paths = []
    config = AgentFeatureConfig(filesystem_stat_enabled=True, project_inspect_enabled=True)

    def prepare(i):
        path = tmp_path / str(i) / "report.pdf"
        path.parent.mkdir()
        path.write_bytes(pdf(f"Thread {i}", 1))
        paths.append(path)
        clock = [1.0]

        def finish_research(messages):
            barrier.wait()
            clock[0] += 60 * minutes
            return ModelResponse.text("Early finish.")

        model = SnapshotReplay([call("filesystem.stat", {"path": str(path)}, "stat"), finish_research,
            call("project.inspect", dict(kind="document", project_path=str(path), pages=[1])),
            assess("no_defect_seen", "Reviewed page one."), ModelResponse.text("Reviewed.")])
        model.supports_native_attachment_tools = True
        runtime = build_agent_runtime(model, config=config, portable_root=tmp_path,
            state_directory=tmp_path / "state", workstation_agent=sessions[0] if sessions else None)
        runtime._clock = lambda: clock[0]
        runtime.set_tool_approval_required(False)
        sessions.append(runtime)

    def run(i):
        return sessions[i].run([{"role": "user", "content": "Check report.pdf"}],
            session_id=f"research-{i}", turn_id="turn-1", portable_root=tmp_path,
            allowed_read_roots=(paths[i].parent,))

    try:
        for i in range(workers):
            prepare(i)
        with ThreadPoolExecutor(workers) as pool:
            outcomes = list(pool.map(run, range(workers)))
        captures = set()
        for i, result in enumerate(outcomes):
            assert result.assistant_text == "Reviewed.", (result.status, result.message)
            assert [x.decision for x in result.verification_decisions] == ["retry", "accepted"]
            read, inspect, review = result.settled_calls
            assert read.result.success and review.result.success
            assert inspect.result.output["artifact_sha256"] == sha256(paths[i].read_bytes()).hexdigest()
            captures.update(result.inspection_deliveries)
            record = sessions[i]._read_run_store(f"research-{i}", "turn-1").record
            assert record.result.verification_decisions == result.verification_decisions
            assert record.nodes[1].proposed_ms <= record.nodes[1].resolved_ms
        assert len(captures) == workers
    finally:
        for session in reversed(sessions):
            session.shutdown()


def test_checkpoint_retains_remaining_corrections(inspector, monkeypatch):
    import json
    from app.orchestration.store import RunStore
    from app.settings.compaction import CompactionConfig
    from tests.test_auto_compaction import Crash, summary_value

    from tests.test_t3_inspection_followthrough import image_messages

    runtime, model, _, args, run, *_ = inspector()
    runtime.auto_compaction = CompactionConfig(enabled=True, recent_tokens=0)
    model.respond = lambda messages: json.dumps(summary_value())
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Early.")])
    model.count_image_message_tokens = lambda messages: (
        model.context_length + 1 if image_messages(messages) else 2000)
    save = RunStore.save_continuation

    def interrupt(store, value, **kw):
        save(store, value, **kw)
        if value.progress["verification_progress"]["retries"]:
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(RunStore, "save_continuation", interrupt)
        with pytest.raises(Crash):
            run(goal_request="Verify report.pdf")
    model.count_image_message_tokens = lambda messages: 2000
    model.responses = iter([ModelResponse.text("Still early."), ModelResponse.text("False pass.")])
    result = run(goal_request="Verify report.pdf")
    assert result.fulfillment == "unfinished" and "PDF" in result.partial_text
    assert [x.decision for x in result.verification_decisions] == ["retry", "retry", "exhausted"]


def test_soft_pressure_preserves_first_delivery(inspector):
    import json
    from app.settings.compaction import CompactionConfig
    from tests.test_auto_compaction import summary_value
    from tests.test_t3_inspection_followthrough import image_messages

    runtime, model, _, args, run, *_ = inspector()
    runtime.auto_compaction = CompactionConfig(enabled=True, soft_threshold=0.65, recent_tokens=0)
    model.respond = lambda messages: json.dumps(summary_value())
    model.count_image_message_tokens = lambda messages: 90000 if image_messages(messages) else 2000
    model.responses = iter([call("project.inspect", args), assess("no_defect_seen", "Reviewed."),
                            ModelResponse.text("Checked.")])
    result = run(goal_request="Check this page visually.")
    assert result.assistant_text == "Checked." and result.inspection_deliveries
    assert result.context_compactions == 1


def test_locked_source_then_delayed_write(tmp_path):
    import msvcrt
    from app.runtime.document_inspection import file_revision, inspect_document

    path = tmp_path / "report.pdf"
    path.write_bytes(pdf("First", 1))
    spec = dict(project_path=str(path), document_revision=file_revision(path.stat()))
    with path.open("r+b") as stream:
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            assert inspect_document(spec, tmp_path)["failure_kind"] == "document_read_failed"
        finally:
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    path.write_bytes(pdf("Final delayed revision", 2))
    assert inspect_document(spec, tmp_path)["failure_kind"] == "document_read_failed"


def test_mid_run_outage_preserves_file_without_replaying_write(inspector, monkeypatch):
    _, model, tool, args, run, approvals, _, _, _, project = inspector()
    path = project / "new.html"
    monkeypatch.setattr(tool, "execute", lambda arguments, context: dict(
        passed=False, failure_kind="browser_executable_missing", inspection_complete=False))
    model.responses = iter([call("filesystem.write_text", {"path": str(path), "text": "Saved."}, "save"),
                            call("project.inspect", args), ModelResponse.text("Verified.")])
    result = run(goal_request="Create a web page.")
    assert result.status == AgentRunStatus.COMPLETED and result.fulfillment == "unknown"
    assert result.assistant_text.startswith("**Verification limits**") and "unavailable" in result.assistant_text
    assert result.completion.verification.has_limitations and len(model.requests) == 3
    assert result.verification_decisions[-1].causes == ("missing_capability",)
    assert path.read_text() == "Saved." and len(approvals) == 2


def test_foreign_image_cannot_cover_a_page():
    foreign = report(1)
    foreign.result.output["image_id"] = "other-thread"
    assert gate(page(1), foreign, page(2), report(2), request="Verify forecast.xlsx",
                deliveries={"image1": "1"*64, "image2": "2"*64, "other-thread": "1"*64})[0]


def test_timeout_never_reuses_previous_pass():
    from app.capabilities.contracts import CapabilityErrorCode
    from tests.test_verification_gate import command

    timeout = receipt("later", "project.verify", {"kind": "test", "project_path": "C:/app"},
                      error=CapabilityErrorCode.TIMED_OUT)
    assert gate(command(), timeout, request="Run pytest.")[0]
    assert gate(timeout, command(), request="Run pytest.") == ((), ())


def test_static_siblings_require_their_own_entry_bytes():
    from tests.test_verification_gate import edit

    def checked(name, digest):
        return receipt(name.replace("%", "-"), "project.inspect", {"kind": "browser", "project_path": "C:/app",
            "url": "http://127.0.0.1:8000/" + name, "server_arguments": ["-m", "http.server", "8000"]},
            {"project_path": "C:/app", "entry_sha256": digest, "preview_ownership": "inspection",
             "passed": True, "inspection_complete": True, "evidence_version": 2,
             "checks": [{"action": "visible", "passed": True}]})

    first, second = edit("C:/app/index.html"), edit("C:/app/a b.html")
    second.result.call_id = "second"
    second.result.output["sha256"] = "2"*64
    calls = first, second, checked("index.html", "1"*64)
    assert gate(*calls)[0]
    assert gate(*calls, checked("a%20b.html", "1"*64))[0]
    assert gate(*calls, checked("a%20b.html", "2"*64)) == ((), ())


def test_defect_blocks_unqualified_reply(inspector):
    _, model, _, args, run, *_ = inspector()
    model.responses = iter([call("project.inspect", args), assess("defect", "Clipped heading."),
                            ModelResponse.text("All verified.")])
    result = run(goal_request="Check this page visually.")
    assert result.fulfillment == "unfinished" and result.assistant_text is None
    assert "defect" in result.partial_text and "All verified" not in result.partial_text
    assert result.verification_decisions[-1].causes == ("finding",)
