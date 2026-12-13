"""Synthetic, scoped delivery evidence through the reader and real request loop."""
from dataclasses import replace
import json
import os

import pytest

from app.conversation.recovery import _project_result
from app.conversation.skill_references import ReferenceCoverage
from app.conversation.store import ConversationStore
from app.inference.protocol import ModelResponse
from app.runtime.cancellation import CancellationToken
from app.runtime.skills.package_format import ReferenceFile
from app.settings.compaction import CompactionConfig
from tests.test_skill_reference_reader_v1 import memory, read
from tests.test_skill_reference_conversations_v1 import PackageModel, conversation, reader_pairs, skill_payload
from tests.test_t3_orchestration import call


PATH = "references/behavior.md"


def receipt(output):
    return {"role": "capability", "result": {"capability": "skill.read_reference", "success": True, "output": output}}


def acknowledge(reader, coverage, messages):
    admitted = tuple(coverage.admitted(messages))
    verified = reader.validate(coverage.binding, CancellationToken(), excerpts=admitted)
    coverage.delivered(verified)


def test_range_union_and_exact_revision(memory):
    skill, storage, reader, _ = memory
    sibling = "references/other/behavior.md"
    storage.value = replace(storage.value, references=tuple(ReferenceFile(p, b"a" * 9000) for p in (PATH, sibling)))
    binding = reader.activate(skill, CancellationToken())
    coverage = ReferenceCoverage(binding)
    last = read(reader, binding, offset=8192)
    assert not last["has_more"] and not last["complete_document"]
    first = read(reader, binding, max_bytes=4096)
    middle = read(reader, binding, offset=4096, max_bytes=4096)
    assert not any(p["complete_document"] for p in [first, middle, last])
    assert not coverage.ranges and not coverage.guidance()
    pages = [last, first, first, read(reader, binding, offset=1024, max_bytes=4096)]
    acknowledge(reader, coverage, [receipt(p) for p in pages])
    assert coverage.ranges == {PATH: [(0, 5120), (8192, 9000)]}
    assert "[5928,5120]" in coverage.guidance()
    followup = ReferenceCoverage(binding, [coverage.changes])
    acknowledge(reader, followup, [receipt(first), receipt(middle), receipt(last)])
    assert list(followup.changes.values()) == [[(5120, 8192)]]
    assert followup.ranges == {PATH: [(0, 9000)]}
    acknowledge(reader, coverage, [receipt(middle)])
    assert coverage.ranges == {PATH: [(0, 9000)]}
    assert '"complete"' in coverage.guidance()
    restored = ReferenceCoverage(binding, [coverage.changes])
    assert restored.ranges == coverage.ranges and not restored.changes
    acknowledge(reader, restored, [receipt(first), receipt(last)])
    assert not restored.changes and sibling not in restored.ranges
    original = binding.resources[0]
    for changed in [replace(binding, skill_name="another"), replace(binding, package_id="0"*64),
                    replace(binding, version="1"*64), replace(binding, resources=(replace(original, sha256="2"*64),)),
                    replace(binding, resources=(replace(original, total_text_bytes=8999),))]:
        fresh = ReferenceCoverage(changed, [coverage.changes])
        assert not fresh.ranges and not list(fresh.admitted([receipt(first)]))
    storage.value = replace(storage.value, references=(ReferenceFile(PATH, b"b" * 9000),))
    assert not ReferenceCoverage(reader.activate(skill, CancellationToken()), [coverage.changes]).ranges


def test_only_projected_utf8_bytes_count(memory):
    skill, storage, reader, _ = memory
    data = ("😀é" * 120 + "\r\nend\n").encode()
    storage.value = replace(storage.value, references=(ReferenceFile(PATH, b"\xef\xbb\xbf" + data),))
    binding = reader.activate(skill, CancellationToken())
    coverage = ReferenceCoverage(binding)
    offset = 0
    while offset < len(data):
        message = receipt(read(reader, binding, offset=offset))
        for limit in (324, 256):
            _project_result(message, text_limit=limit, item_limit=4, anchors=())
        page = message["result"]["output"]
        end = page["end_offset"]
        assert end > offset and page["text"].encode() == data[offset:end]
        assert page["next_offset"] == (end if end < len(data) else None)
        acknowledge(reader, coverage, [message, message])
        assert coverage.ranges == {PATH: [(0, end)]}
        offset = end
    assert '"complete"' in coverage.guidance()


def test_failed_empty_or_mismatched_pages_never_count(memory):
    _, _, reader, binding = memory
    page = read(reader, binding)
    coverage = ReferenceCoverage(binding)
    failed = receipt(page)
    failed["result"]["success"] = False
    messages = [failed, receipt(read(reader, binding, offset=page["total_text_bytes"])),
                receipt({"context_projection_excerpt": "synthetic"}), receipt(dict(page, text="[omitted]")),
                receipt(dict(page, offset=-1)), receipt(dict(page, bytes_returned=0))]
    assert not list(coverage.admitted(messages))
    acknowledge(reader, coverage, [receipt(dict(page, text="?" * page["bytes_returned"]))])
    assert not coverage.ranges
    acknowledge(reader, coverage, [receipt(page)])
    assert page["complete_document"] and coverage.ranges[PATH] == [(0, page["total_text_bytes"])]


class PressureModel(PackageModel):
    context_length = 65536

    def count_message_tokens(self, messages):
        # Force real projection on the first read, then real summary compaction
        # only after the scripted final stat. No coverage code is mocked.
        for message in messages:
            if message["role"] == "capability" and (
                    (len(self.requests) == 1 and '"bytes_returned":4096' in message["content"])
                    or '"capability":"filesystem.stat"' in message["content"]):
                return self.context_length + 1
        return super().count_message_tokens(messages)

    def respond(self, messages):
        from tests.test_auto_compaction import summary_value
        return json.dumps(summary_value())


def page_request(offset):
    def action(messages, definitions):
        refs = skill_payload(messages)["references"]
        assert refs["available"] and PATH in refs["paths"]
        return call("skill.read_reference", {"path": PATH, "version": refs["version"],
                    "offset": offset, "max_bytes": 4096}, f"page-{offset}")
    return action


@pytest.mark.skipif(os.name != "nt", reason="Native Windows skill package conversations")
@pytest.mark.parametrize("fill_gap", [False, True])
def test_progressive_skill_delivery_survives_compaction_and_reopen(tmp_path, fill_gap):
    model = PressureModel()
    with conversation(tmp_path, model=model) as (service, _, root):
        (root / PATH).write_bytes(b"x" * 9000)
        service.agent_runtime.auto_compaction = CompactionConfig(enabled=True, recent_tokens=0)
        service.activate_skill("python-clamp")
        tail = [page_request(256)] if fill_gap else []
        model.actions = iter([page_request(0), page_request(4096), page_request(8192), *tail,
            call("filesystem.stat", {"path": str(tmp_path / "portable")}, "stat"), ModelResponse.text("done")])
        assert service.run("Use the synthetic reference and inspect the portable folder.") == "done"
        turn = service.store.turns()[0]
        assert turn.settled_calls[0].result.output["bytes_returned"] == 4096
        projected = reader_pairs(model.requests[1][0])[-1]["result"]["output"]
        assert projected["bytes_returned"] == projected["next_offset"] == 256
        assert "[256,256]" in model.requests[2][0][0]["content"]
        assert not reader_pairs(model.requests[-1][0]) and turn.outcome.context_compactions == 1
        expected = [(0, 9000)] if fill_gap else [(0, 256), (4096, 9000)]
        assert list(turn.outcome.delivered_references.values()) == [expected]
        status = '"complete"' if fill_gap else "[5160,256]"
        assert status in model.requests[-1][0][0]["content"]
        assert len(json.dumps(turn.outcome.delivered_references)) < 128
        reopened = ConversationStore(tmp_path / "conversation.json")
        scope = (turn.reference_scope.package_id, turn.reference_scope.version)
        assert reopened.reference_deliveries(scope) == [turn.outcome.delivered_references]
        assert not ConversationStore(tmp_path / "unrelated.json").reference_deliveries(scope)
        assert service.run("Continue normally.") == "reply"
        assert status in model.requests[-1][0][0]["content"]


@pytest.mark.skipif(os.name != "nt", reason="Native Windows skill package conversations")
@pytest.mark.parametrize("changed", [False, True])
def test_interrupted_checkpoint_retains_delivery_but_never_restores_authority(tmp_path, monkeypatch, changed):
    from app.agent.bootstrap import build_agent_runtime
    from app.conversation.orchestrator import ConversationService
    from app.orchestration.store import RunStore
    from app.settings.agent import AgentFeatureConfig
    from tests.test_auto_compaction import Crash

    save = RunStore.save_continuation

    def interrupt(store, value, **options):
        save(store, value, **options)
        if value.checkpoints:
            raise Crash()

    portable = tmp_path / "portable"
    config = CompactionConfig(enabled=True, recent_tokens=0)
    scripted = PressureModel([page_request(0), call("filesystem.stat", {"path": str(portable)}, "stat")])
    with conversation(tmp_path, model=scripted) as (service, _, root):
        registry = service.skill_registry
        (root / PATH).write_bytes(b"x" * 9000)
        service.agent_runtime.auto_compaction = config
        service.activate_skill("python-clamp")
        with monkeypatch.context() as patch:
            patch.setattr(RunStore, "save_continuation", interrupt)
            with pytest.raises(Crash):
                service.run("Inspect the synthetic reference and portable folder.")
    if changed:
        (root / PATH).write_bytes(b"y" * 9000)
    model = PackageModel()
    runtime = build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True, auto_compaction=config),
        portable_root=portable, state_directory=portable / "state")
    store = ConversationStore(tmp_path / "conversation.json", preserve_pending=True)
    resumed = ConversationService(model, store, agent_runtime=runtime, portable_root=portable, skill_registry=registry)
    try:
        assert resumed.pending_task is None and resumed.active_skill is None
        resumed.settle_unrecoverable_task()
        assert not model.requests
        assert list(store.turns()[0].outcome.delivered_references.values()) == [[(0, 256)]]
        resumed.activate_skill("python-clamp")
        assert resumed.run("Continue the synthetic task.") == "reply"
        messages = model.requests[0][0]
        assert ("[256,256]" in messages[0]["content"]) is not changed
        if changed:
            assert not reader_pairs(messages)
    finally:
        resumed.shutdown()


@pytest.mark.skipif(os.name != "nt", reason="Native Windows skill package conversations")
def test_failed_submission_after_successful_read_has_no_coverage(tmp_path):
    def failed(messages, definitions):
        raise RuntimeError("scripted provider failure")
    with conversation(tmp_path, actions=[page_request(0), failed]) as (service, _, _):
        service.activate_skill("python-clamp")
        with pytest.raises(RuntimeError):
            service.run("Use the synthetic reference.")
        turn = service.store.turns()[0]
        assert turn.settled_calls[0].result.success and not turn.outcome.delivered_references
