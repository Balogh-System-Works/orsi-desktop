"""Offline T3 inspection evidence. The browser is real, the visual judgments scripted."""
import base64
from hashlib import sha256
import json
import socket

import pytest

from app.agent.contracts import AgentRunStatus
from app.agent.inspection_images import submitted_inspections, without_inspection_pixels
from app.inference.protocol import ModelResponse
from tests.test_t3_inspection_followthrough import inspector, image_messages
from tests.test_t3_orchestration import call


@pytest.mark.parametrize("mode", ["local", "cloud"])
def test_conversation_accepts_inspection_catalog_without_inspecting(inspector, tmp_path, mode):
    from app.conversation.orchestrator import ConversationService
    from app.conversation.prompt import agent_system_prompt, compact_agent_system_prompt
    from app.conversation.store import ConversationStore
    from app.security.host_access import HostAccessPolicy

    runtime, model, _, _, _, approvals, executions, _, app, _ = inspector(vision=mode)
    model.mode = mode
    model.responses = iter([ModelResponse.text("No inspection performed.")])
    policy = HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)
    service = ConversationService(model, ConversationStore(app / "conversation.json"),
        agent_runtime=runtime, portable_root=app, allowed_read_roots=(tmp_path,), host_access_policy=policy)
    try:
        assert service.run("Design a furniture product page. Do not inspect it yet.") == "No inspection performed."
        (_, definitions), = model.requests
        names = tuple(d.name for d in definitions)
        assert {"project.inspect", "project.assess"} <= set(names)
        assert not approvals and not executions
        assert "project.assess" in agent_system_prompt(service.host_read_scope, names)
        with pytest.raises(ValueError, match="unsupported catalog"):
            compact_agent_system_prompt(service.host_read_scope, names + ("project.unknown",))
    finally:
        service.shutdown()


def assess(status, detail, identity="review"):
    def respond(messages):
        parts = image_messages(messages)[-1]["content"]
        key = parts[0]["text"].split("Image IDs in order: ")[1]
        pixels = base64.b64decode(parts[-1]["image_url"]["url"].split(",")[1])
        receipt = next(m["result"]["output"] for m in reversed(messages)
                       if m["role"] == "capability" and m["result"]["capability"] == "project.inspect")
        assert sha256(pixels).hexdigest() == receipt["screenshot_sha256"]
        assert receipt["screenshot_path"] == key and receipt["passed"]
        return call("project.assess", dict(image_id=key, status=status, detail=detail), identity)
    return respond


def test_browser_defect_edit_and_reinspection(inspector):
    runtime, model, _, args, run, _, _, _, app, project = inspector(real=True)
    path = project / "index.html"
    html = """<link rel="icon" href="data:,"><style>
    body{font:40px Arial} .price{position:absolute;top:10px;left:8px;background:orange}
    </style><div id="title">Reserve a workshop</div><div class="price">$35 per seat</div>"""
    path.write_text(html)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    args.update(url=f"http://127.0.0.1:{port}/",
                server_arguments=["-m", "http.server", str(port), "--bind", "127.0.0.1"],
                steps=[{"action": "visible", "target": "#title"}])
    fixed = html.replace("position:absolute", "position:static")
    model.responses = iter([call("filesystem.read_text", {"path": str(path)}, "read"),
        call("project.inspect", args, "before"), assess("defect", "Price obscures the title."),
        call("filesystem.write_text", {"path": str(path), "text": fixed}, "edit"),
        call("project.inspect", args, "after"), assess("no_defect_seen", "Price below the title.", "second"),
        ModelResponse.text("Reviewed.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED, result.message
    assert path.read_text() == fixed and len(model.requests) == 7
    assert all(s.result.success for s in result.settled_calls)
    before, after = result.inspection_evidence.values()
    summary = result.completion.verification
    original, corrected = summary.inspections
    assert original.stale and not corrected.stale and not summary.has_unresolved_findings
    assert corrected.regions[0].region == (0, 0, 1280, 800)
    assert corrected.regions[0].model_assessment == "no_defect_seen"
    assert before["assessment"] == "defect" and before["stale"]
    assert before["invalidated_by"] == result.settled_calls[3].result.call_id
    assert before["invalidated_by_save"] and after["reinspection_of"] == next(iter(result.inspection_evidence))
    assert "defect stale" in model.requests[4][0][0]["content"]
    assert before["detail"] == "Price obscures the title."
    assert after["assessment"] == "no_defect_seen" and not after["stale"]
    assert before["digest"] != after["digest"] and before["call_id"] != after["call_id"]
    assert before["page"] == after["page"] == args["url"]
    assert before["viewport"] == after["viewport"] == [1280, 800]
    assert run().inspection_evidence == result.inspection_evidence
    assert "data:image" not in next((app / "state/runs_v2").glob("*.json")).read_text()

    # Conversation outcomes store settlements separately. Replay the edit on a later turn.
    from app.conversation.store import ConversationStore
    store = ConversationStore(app / "conversation.json")
    for index, batch in enumerate((result.settled_calls[:3], result.settled_calls[3:])):
        ids = {s.result.output.get("screenshot_path") for s in batch if s.call.capability == "project.inspect"}
        deliveries = {k: v for k, v in result.inspection_deliveries.items() if k in ids}
        store.finish_turn(store.begin_turn("Review"), result.model_copy(update={
            "settled_calls": batch, "inspection_deliveries": deliveries, "delivered_visuals": tuple(deliveries.values())}))
        assert next(iter(store.inspection_evidence().values()))["stale"] == bool(index)
    assert ConversationStore(store.path).inspection_evidence() == result.inspection_evidence


@pytest.mark.parametrize("status", [None, "uncertain", "incomplete", "defect", "no_defect_seen"])
def test_delivery_is_separate_from_optional_assessment(inspector, status):
    _, model, _, args, run, *_ = inspector()
    reports = [assess(status, "Synthetic observation.")] if status else []
    model.responses = iter([call("project.inspect", args), *reports, ModelResponse.text("Looks good.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 2 + len(reports)
    image, = result.inspection_evidence.values()
    assert image["delivered"] and image["assessment"] == status
    assert run().inspection_evidence == result.inspection_evidence


@pytest.mark.parametrize("vision", ["cloud", "none"])
def test_reject_foreign_or_undelivered_id(inspector, vision):
    _, model, _, args, run, *_ = inspector(vision=vision)
    def invalid(messages):
        key = messages[-2]["result"]["output"]["screenshot_path"]
        return call("project.assess", dict(image_id=key if vision == "none" else "foreign",
                    status="defect", detail="Unknown"), "invalid")
    model.responses = iter([call("project.inspect", args), invalid, ModelResponse.text("Unverified.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED
    assert not result.settled_calls[-1].result.success
    image, = result.inspection_evidence.values()
    assert image["assessment"] is None and image["delivered"] == (vision == "cloud")


def test_projection_and_changed_pixels(inspector):
    _, model, _, args, run, *_ = inspector()
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Done.")])
    result = run()
    messages = model.requests[1][0]
    parts = image_messages(messages)[0]["content"]
    key, digest = next(iter(result.inspection_deliveries.items()))
    pending = {parts[0]["text"]: [(1, key, digest)]}
    assert submitted_inspections(messages, pending) == {key: digest}
    stripped = without_inspection_pixels(messages)
    assert not submitted_inspections(stripped, pending) and "data:image" not in json.dumps(stripped)
    parts[1]["image_url"]["url"] = "data:image/png;base64,QQ=="
    assert not submitted_inspections(messages, pending)


def test_identical_checkpoint_and_final_are_independent(inspector, monkeypatch):
    _, model, tool, args, run, *_ = inspector()
    execute = tool.execute
    def capture(arguments, context):
        output = execute(arguments, context)
        images = tool._inspection_images[context.call_id]
        key = f"inspection:{context.call_id}/checkpoint-0.png"
        images[key] = images[output["screenshot_path"]]
        output["checkpoints"] = [dict(label="pricing", screenshot_sha256=output["screenshot_sha256"],
                                      screenshot_path=key, screenshot_dimensions=[16, 12])]
        return output
    monkeypatch.setattr(tool, "execute", capture)
    def report(messages):
        parts = image_messages(messages)[0]["content"]
        keys = parts[0]["text"].split("Image IDs in order: ")[1].split(", ")
        return call("project.assess", dict(image_id=keys[0], status="defect", detail="Clipped price"), "one")
    model.responses = iter([call("project.inspect", args), report, ModelResponse.text("Partial.")])
    result = run()
    checkpoint, final = result.inspection_evidence.values()
    assert len(result.delivered_visuals) == 1 and len(result.inspection_deliveries) == 2
    assert checkpoint["section"] == "pricing" and checkpoint["assessment"] == "defect"
    assert final["assessment"] is None and final["delivered"]


@pytest.mark.parametrize("cancel", [True, False])
def test_unacknowledged_provider_request(inspector, cancel):
    from app.runtime.cancellation import CancellationSource
    source = CancellationSource()
    _, model, _, args, run, *_ = inspector()
    def fail(messages):
        assert image_messages(messages)
        if cancel:
            source.cancel()
            return ModelResponse.text("Done.")
        raise RuntimeError("scripted failure")
    model.responses = iter([call("project.inspect", args), fail])
    result = run(cancellation=source.token)
    assert len(model.requests) == 2 and not result.inspection_deliveries and not result.delivered_visuals
    assert not next(iter(result.inspection_evidence.values()))["delivered"]


@pytest.mark.parametrize("drop", [True, False])
def test_compaction_restart_does_not_restore_pixels(inspector, monkeypatch, drop):
    from app.orchestration.store import RunStore
    from app.settings.compaction import CompactionConfig
    from tests.test_auto_compaction import Crash, summary_value

    runtime, model, tool, args, run, _, executions, data, app, _ = inspector()
    execute = tool.execute
    hints = {"region": {"x": 0, "y": 120, "width": 16, "height": 12},
             "findings": [{"category": "text_overlap", "status": "advisory"}], "truncated": False}
    def capture(arguments, context):
        return dict(execute(arguments, context), layout_diagnostics=hints,
                    source_files_verified=True, source_fingerprint="a"*64)
    monkeypatch.setattr(tool, "execute", capture)
    runtime.auto_compaction = CompactionConfig(enabled=True, recent_tokens=0)
    def count(messages):
        if image_messages(messages) and (drop or any(m.get("role") == "capability" and
                m["result"]["capability"] == "project.assess" for m in messages)):
            return model.context_length + 1
        return 2000
    model.count_image_message_tokens = count
    model.respond = lambda messages: json.dumps(summary_value())
    model.responses = iter([call("project.inspect", args), assess("defect", "Obscured title.")])
    save = RunStore.save_continuation
    def interrupt(store, value, **kw):
        save(store, value, **kw)
        if value.checkpoints:
            raise Crash()
    with monkeypatch.context() as patch:
        patch.setattr(RunStore, "save_continuation", interrupt)
        with pytest.raises(Crash):
            run()
    persisted = next((app / "state/runs_v2").glob("*.json")).read_text()
    assert "data:image" not in persisted and base64.b64encode(data).decode() not in persisted
    model.responses = iter([ModelResponse.text("Finished with limitations.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(executions) == 1
    assert not image_messages(model.requests[-1][0])
    image, = result.inspection_evidence.values()
    assert image["delivered"] is not drop
    assert image["assessment"] == (None if drop else "defect")
    assert image["layout_diagnostics"] == hints and image["source_fingerprint"] == "a"*64
    summary = result.completion.verification
    region, = summary.inspections[0].regions
    assert region.delivered is not drop and region.model_assessment == image["assessment"]
    assert region.advisory_count == 1 and summary.has_unresolved_findings
