"""Synthetic package checks and scripted conversation requests. No live inference."""
from dataclasses import replace
import json
import os

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.openai_tools import normalize_responses_calls, responses_function_tools, responses_input
from app.inference.protocol import ModelResponse
from app.runtime.cancellation import CancellationToken
from app.runtime.skills import SkillInstallError, SkillParseError, SkillParseErrorCode, parse_skill
from app.runtime.skills.import_source import SkillImportError, install_import, prepare_import
from app.runtime.skills.reference_reader import PackageSnapshot, ReferenceErrorCode, ReferenceReadError, SkillReferenceReader
from app.settings.agent import AgentFeatureConfig
from app.settings.compaction import CompactionConfig
from tests.test_skill_package_install_v1 import manager
from tests.test_skill_reference_conversations_v1 import (
    PackageModel, conversation, reader_pairs, request_reference, skill_payload,
)
from tests.test_skill_reference_coverage import PressureModel
from tests.test_skill_reference_reader_v1 import MemoryStorage
from tests.test_t3_orchestration import call


NATIVE = pytest.mark.skipif(os.name != "nt", reason="Native skill package conversations")
MAIN = """---
name: synthetic-review
description: Review a supplied design
mode: review
version: "1.2"
private-note: HIDDEN-METADATA
reference_requirements:
  required:
    - references/core.md
    - references/review.md
  conditional:
    - path: references/motion.md
      when: Implementing animation
    - path: references/library.md
      when: Integrating external libraries
  optional:
    - references/examples.md
---
Review the supplied design.
"""
FILES = {"core": "CORE-" * 1200, "review": "Check the final result.",
         "motion": "Explain transitions.", "library": "Review dependencies.", "examples": "OPTIONAL-BODY"}
STATIC = ["not_applicable", "not_applicable"]
MOTION = ["not_applicable", "applicable"]  # library then motion in sorted inventory order
UNKNOWN = ["unresolved", "unresolved"]


def parse(root, text):
    return parse_skill(text, root_path=root, source_path=root / "SKILL.md")


@pytest.mark.parametrize("value", [
    "null", "[]", "{}", "{other: [references/core.md]}", "{required: references/core.md}",
    "{optional: []}", "{required: [42]}", "{required: [references/core.md, references/core.md]}",
    "{required: [references/core.md], optional: [references/core.md]}",
    "{conditional: [references/core.md]}", "{conditional: [{path: references/core.md}]}",
    "{conditional: [{path: references/core.md, when: '  '}]}",
    "{conditional: [{path: references/core.md, when: true}]}",
    "{conditional: [{path: references/core.md, when: test, execute: true}]}",
    "{conditional: [{path: references/core.md, when: " + "x" * 161 + "}]}",
    "{required: [references/../secret.md]}", "{optional: [../references/other.md]}",
    "{required: ['C:/references/core.md']}", "{required: ['references\\core.md']}",
    "{optional: [references/CON.md]}",
    "{required: [" + ", ".join(f"references/{i}.md" for i in range(33)) + "]}",
    "{conditional: [" + ", ".join("{path: references/%d.md, when: %s}" % (i, "x" * 160)
                                    for i in range(13)) + "]}",
])
def test_bad_declarations_are_content_free_metadata_errors(tmp_path, value):
    with pytest.raises(SkillParseError) as error:
        parse(tmp_path, f"---\nname: study\ndescription: Study\nreference_requirements: {value}\n---\nTask")
    assert error.value.code == SkillParseErrorCode.INVALID_METADATA
    assert error.value.field == "reference_requirements" and "references/" not in str(error.value)


def test_missing_inventory_rejected_even_without_installer(tmp_path):
    storage = MemoryStorage(PackageSnapshot("test", MAIN.encode(), ()))
    with pytest.raises(ReferenceReadError) as error:
        SkillReferenceReader(storage).activate(parse(tmp_path, MAIN), CancellationToken())
    assert error.value.code == ReferenceErrorCode.INVALID_PACKAGE


def package(tmp_path):
    root = tmp_path / "synthetic"
    (root / "references").mkdir(parents=True)
    (root / "SKILL.md").write_text(MAIN, encoding="utf-8")
    for name, body in FILES.items():
        (root / f"references/{name}.md").write_bytes(body.encode())
    return root


@NATIVE
def test_declarations_require_exact_snapshot_membership_on_preview_and_publication(tmp_path):
    root = package(tmp_path)
    installer = manager(tmp_path)
    with pytest.raises(SkillImportError, match="complete skill folder"):
        prepare_import(str(root / "SKILL.md"))
    preview = prepare_import(str(root))
    item, = preview.packages
    incomplete = replace(item, references=item.references[:-1])
    with pytest.raises(SkillInstallError) as error:
        install_import(installer, replace(preview, packages=(incomplete,)))
    assert error.value.code.value == "invalid_package"
    (root / "SKILL.md").write_text(MAIN.replace("examples.md", "Examples.md"), encoding="utf-8")
    with pytest.raises(SkillInstallError) as error:
        prepare_import(str(root))
    assert error.value.code.value == "invalid_package" and not installer.storage_root.exists()


def activate(service, source):
    service.install_skill(prepare_import(str(source)))
    skill = service.activate_skill("synthetic-review")
    assert skill.metadata["mode"] == "review" and skill.metadata["version"] == "1.2"
    assert skill.metadata["reference_requirements"]["conditional"][0]["when"] == "Implementing animation"
    return skill.root_path


def page(name, offset=0, size=4096, report=None):
    def action(messages, definitions):
        inventory = skill_payload(messages)["references"]
        args = {"path": f"references/{name}.md", "version": inventory["version"],
                "offset": offset, "max_bytes": size}
        if report is not None:
            args["applicability"] = report
        return call("skill.read_reference", args, f"{name}-{offset}")
    return action


def check_request(request, coverage, report):
    messages, definitions = request
    inventory = skill_payload(messages)["references"]
    assert inventory["paths"] == [f"references/{name}.md" for name in sorted(FILES)]
    assert inventory["requirements"] == ["required", "optional", {"conditional": "Integrating external libraries"},
                                          {"conditional": "Implementing animation"}, "required"]
    assert "HIDDEN-METADATA" not in json.dumps(messages) and "OPTIONAL-BODY" not in json.dumps(messages)
    system = messages[0]["content"]
    assert "Historical delivery does not imply current availability" in json.dumps(messages)
    assert "null for none, or complete. " + json.dumps(coverage, separators=(",", ":")) in system
    assert "Model-reported applicability this turn" in system
    assert system.endswith(json.dumps(report, separators=(",", ":")))
    tool = next(d for d in definitions if d.name == "skill.read_reference")
    assert tool.input_schema["properties"]["max_bytes"]["maximum"] == 4096
    assert tool.input_schema["properties"]["max_lines"]["maximum"] == 80
    assert "applicability" in tool.input_schema["properties"]
    assert responses_function_tools((tool,))[0]["strict"]


@NATIVE
def test_static_expansion_narrowing_and_legacy_replacement(tmp_path):
    model = PackageModel()
    model.context_length = 65536
    with conversation(tmp_path, model=model) as (service, _, _):
        activate(service, package(tmp_path))
        assert not model.requests
        model.actions = iter([page("core", report=STATIC), page("core", 2048), page("review"),
                              ModelResponse.text("Static review.")])
        assert service.run("Review a static design without external libraries.") == "Static review."
        assert len(model.requests) == 4 and not model.router_requests
        check_request(model.requests[0], [None] * 5, UNKNOWN)
        assert not reader_pairs(model.requests[0][0]) and "CORE-" not in json.dumps(model.requests[0][0])
        check_request(model.requests[1], [None] * 5, STATIC)  # First page only now being submitted.
        check_request(model.requests[2], [[4096, 4096], None, None, None, None], STATIC)
        check_request(model.requests[3], ["complete", None, None, None, None], STATIC)
        first = service.store.turns()[0]
        # Strict wire schemas use null for omitted optional arguments.
        wire = [v for v in responses_input(*model.requests[3]) if v.get("type") == "function_call"]
        assert [json.loads(v["arguments"])["applicability"] for v in wire] == [STATIC, None, None]
        decoded = normalize_responses_calls(wire, model.requests[3][1], ModelResponse.text("ok").completion)
        assert decoded.capability_calls == tuple(s.call for s in first.settled_calls)
        assert [s.call.arguments["path"] for s in first.settled_calls] == [
            "references/core.md", "references/core.md", "references/review.md"]
        assert [(0, 6000)] in first.outcome.delivered_references.values()
        complete = ["complete", None, None, None, "complete"]
        model.actions = iter([page("motion", size=8, report=MOTION), ModelResponse.text("Motion review incomplete.")])
        assert service.run("Add animation.") == "Motion review incomplete."
        assert len(model.requests) == 6
        check_request(model.requests[4], complete, UNKNOWN)
        check_request(model.requests[5], complete, MOTION)
        assert list(service.store.turns()[1].outcome.delivered_references.values()) == [[(0, 8)]]
        model.actions = iter([page("review", report=STATIC), ModelResponse.text("Static again.")])
        assert service.run("Remove animation and recheck the review guidance.") == "Static again."
        assert len(model.requests) == 8
        partial = ["complete", None, None, [8, 8], "complete"]
        check_request(model.requests[6], partial, UNKNOWN)
        check_request(model.requests[7], partial, STATIC)
        assert not service.store.turns()[2].outcome.delivered_references
        service.activate_skill("python-clamp")
        model.actions = iter([request_reference(), ModelResponse.text("Legacy.")])
        assert service.run("Inspect the clamp behavior.") == "Legacy."
        assert len(model.requests) == 10
        messages, tools = model.requests[8]
        assert "requirements" not in skill_payload(messages)["references"]
        assert "applicability" not in next(t for t in tools if t.name == "skill.read_reference").input_schema["properties"]
        assert "Implementing animation" not in json.dumps(messages) and not reader_pairs(messages)
        assert "lower exceeds upper" in json.dumps(model.requests[9][0])
        service.deactivate_skill()
        assert service.run("Continue.") == "reply"
        messages, tools = model.requests[-1]
        assert "ACTIVE SKILL" not in json.dumps(messages) and "Prior reference delivery" not in json.dumps(messages)
        assert "skill.read_reference" not in {d.name for d in tools}


@NATIVE
def test_partial_required_unresolved_and_revised_conditions_do_not_gate_finals(tmp_path):
    with conversation(tmp_path) as (service, model, _):
        activate(service, package(tmp_path))
        model.actions = iter([ModelResponse.text("Motion applies. No reads yet."), page("core", size=12),
                              ModelResponse.text("Only part inspected."), page("core", 12, 12, STATIC),
                              page("core", 24, 12, MOTION), ModelResponse.text("Still incomplete.")])
        assert service.run("Can you give a preliminary response?") == "Motion applies. No reads yet."
        assert len(model.requests) == 1 and not service.store.turns()[0].settled_calls
        assert service.run("Inspect only the start.") == "Only part inspected."
        assert len(model.requests) == 3
        check_request(model.requests[2], [None] * 5, UNKNOWN)
        assert service.run("Consider animation as you continue.") == "Still incomplete."
        assert len(model.requests) == 6
        check_request(model.requests[3], [[12, 12], None, None, None, None], UNKNOWN)
        check_request(model.requests[4], [[12, 12], None, None, None, None], STATIC)
        check_request(model.requests[5], [[24, 24], None, None, None, None], MOTION)
        assert all(t.outcome.status == AgentRunStatus.COMPLETED for t in service.store.turns())
        assert list(service.store.turns()[-1].outcome.delivered_references.values()) == [[(12, 36)]]
        assert not model.router_requests and service._references.binding is None


@NATIVE
@pytest.mark.parametrize("category", ["required", "optional"])
def test_unconditional_declarations_keep_the_original_reader_schema(tmp_path, category):
    source = package(tmp_path)
    text = MAIN.split("reference_requirements:")[0] + (
        f"reference_requirements:\n  {category}: [references/review.md]\n---\nReview.\n")
    (source / "SKILL.md").write_text(text, encoding="utf-8")
    with conversation(tmp_path) as (service, model, _):
        service.install_skill(prepare_import(str(source)))
        service.activate_skill("synthetic-review")
        assert service.run("Give an initial answer.") == "reply"
        (messages, tools), = model.requests
        assert skill_payload(messages)["references"]["requirements"] == [None] * 4 + [category]
        assert "applicability" not in next(t for t in tools if t.name == "skill.read_reference").input_schema["properties"]
        assert "Model-reported applicability" not in messages[0]["content"] and not service.store.turns()[0].settled_calls


@NATIVE
def test_undeclared_and_optional_remain_readable_without_assessing_conditions(tmp_path):
    source = package(tmp_path)
    (source / "references/00-other.md").write_bytes(b"Extra notes")
    with conversation(tmp_path, actions=[page("00-other"), page("examples"), ModelResponse.text("Done.")]) as (
            service, model, _):
        activate(service, source)
        assert service.run("Inspect the extra notes and examples.") == "Done."
        assert service.run("Report the past reads.") == "reply"
        messages = model.requests[-1][0]
        assert skill_payload(messages)["references"]["requirements"][:3] == [None, "required", "optional"]
        assert '["complete",null,"complete",null,null,null]' in messages[0]["content"]
        assert messages[0]["content"].endswith('["unresolved","unresolved"]')
        assert not service.store.turns()[-1].settled_calls


@NATIVE
@pytest.mark.parametrize("report", [["applicable"], ["forged", "applicable"]])
def test_bad_assessments_supply_neither_evidence_nor_guidance(tmp_path, report):
    with conversation(tmp_path, actions=[page("core", report=report), ModelResponse.text("Invalid.")]) as (
            service, model, _):
        activate(service, package(tmp_path))
        assert service.run("Try a read.") == "Invalid."
        turn, = service.store.turns()
        assert not turn.settled_calls[0].result.success and not turn.outcome.delivered_references
        assert len(model.requests) == 2 and "forged" not in model.requests[-1][0][0]["content"]
        check_request(model.requests[-1], [None] * 5, UNKNOWN)


@NATIVE
def test_declared_but_disabled_never_loads_or_advertises_inventory(tmp_path, monkeypatch):
    with conversation(tmp_path, references=False) as (service, model, _):
        activate(service, package(tmp_path))
        monkeypatch.setattr(service._references.reader._storage, "snapshot", lambda *a: pytest.fail("disabled"))
        assert service.run("Review this.") == "reply"
        messages, tools = model.requests[0]
        assert skill_payload(messages)["references"] == {"available": False, "reason": "tools_disabled"}
        assert "Implementing animation" not in json.dumps(messages)
        assert "skill.read_reference" not in {d.name for d in tools}


@NATIVE
@pytest.mark.parametrize("metadata", [False, True])
def test_revision_change_hides_stale_requirements_receipts_and_progress(tmp_path, metadata):
    with conversation(tmp_path, actions=[page("review", report=MOTION), ModelResponse.text("First.")]) as (
            service, model, _):
        root = activate(service, package(tmp_path))
        service.run("Inspect.")
        initial = skill_payload(model.requests[0][0])["references"]
        if metadata:
            (root / "SKILL.md").write_text(MAIN.replace("Implementing animation", "Reviewing motion"), encoding="utf-8")
        else:
            (root / "references/review.md").write_bytes(b"Changed.")
        service.run("Continue.")
        stale, tools = model.requests[-1]
        assert not skill_payload(stale)["references"]["available"]
        assert "Implementing animation" not in json.dumps(stale) and not reader_pairs(stale)
        assert "skill.read_reference" not in {d.name for d in tools}
        service.skill_registry.reload()
        service.activate_skill("synthetic-review")
        service.run("Review the revision.")
        fresh = model.requests[-1][0]
        inventory = skill_payload(fresh)["references"]
        assert inventory["version"] != initial["version"] and not reader_pairs(fresh)
        assert inventory["requirements"][3] == {"conditional": "Reviewing motion" if metadata else "Implementing animation"}
        assert '[null,null,null,null,null]' in fresh[0]["content"]
        assert fresh[0]["content"].endswith('["unresolved","unresolved"]')


@NATIVE
@pytest.mark.parametrize("crash", [False, True])
def test_projected_coverage_and_applicability_across_compaction_and_recovery(tmp_path, monkeypatch, crash):
    from app.orchestration.store import RunStore
    from tests.test_auto_compaction import Crash

    portable = tmp_path / "portable"
    config = CompactionConfig(enabled=True, recent_tokens=0)
    model = PressureModel([page("core", report=MOTION), call("filesystem.stat", {"path": str(portable)}, "stat"),
                           ModelResponse.text("Partial.")])
    expected = [[256, 256], None, None, None, None]
    with conversation(tmp_path, model=model) as (service, _, _):
        registry = service.skill_registry
        activate(service, package(tmp_path))
        service.agent_runtime.auto_compaction = config
        if crash:
            original = RunStore.save_continuation

            def interrupt(store, value, **options):
                original(store, value, **options)
                if value.checkpoints:
                    raise Crash()

            with monkeypatch.context() as patch:
                patch.setattr(RunStore, "save_continuation", interrupt)
                with pytest.raises(Crash):
                    service.run("Review with motion and check the folder.")
        else:
            assert service.run("Review with motion and check the folder.") == "Partial."
            assert service.store.turns()[0].outcome.context_compactions == 1
            summary = service.store.turns()[0].outcome.completion.verification
            core = summary.references[0]
            assert summary.has_limitations and core.covered_bytes == 256 and core.final_context_bytes == 0
            check_request(model.requests[-1], expected, MOTION)
            assert not reader_pairs(model.requests[-1][0]) and "CORE-" not in json.dumps(model.requests[-1][0])
        assert reader_pairs(model.requests[1][0])[-1]["result"]["output"]["bytes_returned"] == 256

    # A new service never inherits skill authority, even from a saved continuation.
    for isolated in (False, True):
        model = PackageModel()
        runtime = build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True, auto_compaction=config),
            portable_root=portable, state_directory=portable / "state")
        store = ConversationStore(tmp_path / ("other.json" if isolated else "conversation.json"), preserve_pending=True)
        resumed = ConversationService(model, store, agent_runtime=runtime, portable_root=portable, skill_registry=registry)
        try:
            assert resumed.active_skill is None and resumed.pending_task is None
            if crash and not isolated:
                resumed.settle_unrecoverable_task()
            assert not model.requests and resumed._references.binding is None
            resumed.activate_skill("synthetic-review")
            assert resumed.run("Resume the review.") == "reply"
            assert len(model.requests) == 1
            check_request(model.requests[0], [None] * 5 if isolated else expected, UNKNOWN)
            summary = resumed.store.turns()[-1].outcome.completion.verification
            # The prior delivery was 256 bytes. A reopened conversation can
            # submit the original 4096-byte receipt to this fresh request.
            pages = reader_pairs(model.requests[0][0])
            assert [p["result"]["output"]["bytes_returned"] for p in pages] == ([] if isolated else [4096])
            core = summary.references[0]
            assert core.covered_bytes == core.final_context_bytes == (0 if isolated else 4096)
            assert summary.references[3].applicability == "unresolved" and summary.has_limitations
        finally:
            resumed.shutdown()
