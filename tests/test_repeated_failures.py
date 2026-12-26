"""A call that keeps failing the same way ends the turn. Productive repeats do not."""
import json
import sys

import pytest

from app.agent.contracts import AgentRunStatus
from app.capabilities.contracts import CapabilityResult
from app.inference.protocol import ModelCapabilityCall, ModelProtocolFailureCode, ModelResponse
from app.orchestration.repetition import REPEATED_FAILURE_GUIDANCE, failure_reason
from app.orchestration.store import RunStore
from app.settings.agent import AgentRuntimeLimits
from tests.test_auto_compaction import Crash, Script, call, summary_value
from tests.test_elp_02 import DONE, OBJECTIVE, path_call, shell, task


def bad_edit(path, identity, **arguments):
    return path_call("filesystem.edit_text", path, identity, old_text="missing", new_text="changed", **arguments)


def missing(project, identity, name="missing.txt"):
    return path_call("filesystem.stat", project / name, identity)


def guidance(request):
    messages, _ = request
    return sum(message.get("content") == REPEATED_FAILURE_GUIDANCE for message in messages)


def test_identical_failing_call_warns_once_and_then_stops(task):
    make, project = task
    runtime, model, args, _ = make([*(missing(project, f"stat-{index}") for index in range(6)), DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL and len(model.requests) == 6
    assert "filesystem.stat call failed 6 times (not found)" in result.message
    assert str(project) not in result.message
    assert len(result.settled_calls) == 6 and result.completion.local_stop_reason == "repeated_call"
    assert "Task stopped before completion." in result.partial_text
    assert [guidance(request) for request in model.requests] == [0, 0, 1, 1, 1, 1]


def test_rereads_and_reworded_explanations_do_not_renew_a_failing_edit(task):
    make, project = task
    path = project / "answer.txt"
    path.write_text("before")
    replies = []
    for index in range(8):
        replies += [bad_edit(path, f"edit-{index}", reversal_reason=f"Reason {index}"),
                    path_call("filesystem.read_text", path, f"read-{index}")]
    runtime, model, args, approvals = make([*replies, DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL
    # Only the first read is new.
    assert len(model.requests) == 13 and not approvals and path.read_text() == "before"


def test_repeating_the_same_successful_change_does_not_renew_a_failure(task):
    make, project = task
    replies = []
    for index in range(8):
        replies += [missing(project, f"stat-{index}"),
                    path_call("filesystem.write_text", project / "note.txt", f"write-{index}", text="same")]
    runtime, model, args, _ = make([*replies, DONE])
    result = runtime.run(OBJECTIVE, **args)
    # The first write is new and renews the count. Its repetitions are not.
    assert result.status == AgentRunStatus.REPEATED_CALL and len(model.requests) == 13


def test_new_changes_between_failures_let_the_task_finish(task):
    make, project = task
    replies = []
    for index in range(8):
        replies += [missing(project, f"stat-{index}"),
                    path_call("filesystem.write_text", project / "note.txt", f"write-{index}", text=f"stage {index}")]
    runtime, model, args, _ = make([*replies, DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 17
    assert not any(guidance(request) for request in model.requests)


def test_long_productive_run_survives_an_unrelated_recurring_failure(task):
    make, project = task
    replies = []
    for index in range(80):
        (project / f"source-{index}.txt").write_text(f"fact {index}")
        replies.append(path_call("filesystem.read_text", project / f"source-{index}.txt", f"read-{index}"))
        if index % 5 == 0:
            replies.append(missing(project, f"missing-{index}"))
    runtime, model, args, _ = make([*replies, DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.COMPLETED, result.message
    assert len(model.requests) == 97 and not any(guidance(request) for request in model.requests)


def test_distinct_failures_and_repeated_successes_are_not_counted_together(task):
    make, project = task
    (project / "present.txt").write_text("fixture")
    replies = [missing(project, f"stat-{index}", f"missing-{index}.txt") for index in range(8)]
    replies += [missing(project, f"present-{index}", "present.txt") for index in range(8)]
    runtime, model, args, _ = make([*replies, DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.COMPLETED and len(result.settled_calls) == 16


def test_duplicates_in_one_reply_count_once(task):
    make, project = task
    calls = tuple(ModelCapabilityCall(provider_call_id=f"same-{index}", capability="filesystem.stat",
        arguments={"path": str(project / "missing.txt")}) for index in range(8))
    runtime, model, args, _ = make([ModelResponse.calls(calls), DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.COMPLETED and len(result.settled_calls) == 8
    assert not guidance(model.requests[-1])


def test_parallel_read_batches_with_the_same_failure_stop(task):
    make, project = task
    (project / "present.txt").write_text("fixture")
    batches = [ModelResponse.calls((missing(project, f"missing-{index}").capability_calls[0],
                                    missing(project, f"present-{index}", "present.txt").capability_calls[0]))
               for index in range(8)]
    runtime, model, args, _ = make([*batches, DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL and len(model.requests) == 7  # The first batch had a new read.
    assert len(result.settled_calls) == 14  # Every sibling of the last batch keeps its result.


@pytest.mark.parametrize("allowed", [1, 3])
def test_limit_follows_the_configured_allowance(task, allowed):
    make, project = task
    runtime, model, args, _ = make([*(missing(project, f"stat-{index}") for index in range(12)), DONE])
    runtime.limits = AgentRuntimeLimits(max_identical_calls=allowed)
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL and len(model.requests) == allowed * 3


@pytest.mark.parametrize("code,capability", [
    (ModelProtocolFailureCode.UNKNOWN_CAPABILITY, "unknown.tool"),
    (ModelProtocolFailureCode.MALFORMED_ARGUMENTS, "filesystem.stat"),
])
def test_endless_rejected_proposals_stop(task, code, capability):
    make, _ = task
    rejected = ModelResponse.failure(code, "Synthetic rejection.", provider_call_id="invalid", capability=capability)
    runtime, model, args, _ = make([*([rejected] * 10), DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL and len(model.requests) == 6
    assert "rejected 6 times in a row" in result.message and not result.settled_calls


def test_endless_rejected_edit_batches_stop(task):
    make, project = task
    path = project / "answer.txt"
    path.write_text("before")
    edits = tuple(bad_edit(path, f"edit-{index}").capability_calls[0] for index in range(2))
    runtime, model, args, approvals = make([*([ModelResponse.calls(edits)] * 10), DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL and len(model.requests) == 6
    assert "duplicate target" in result.message and not approvals and path.read_text() == "before"


def test_restart_keeps_the_failure_count(task, monkeypatch):
    make, project = task
    replies = [missing(project, f"stat-{index}") for index in range(4)]
    replies[-1] = replies[-1].model_copy(update={"assistant_text": "Progress notes. " * 1_400})
    unanchored = json.dumps(summary_value(completed_actions=[{"text": "Unanchored", "call_ids": ["unknown-receipt"]}]))
    runtime, _, args, _ = make([], compaction=True, model=Script(replies, summary=unanchored))
    runtime.limits = runtime.limits.model_copy(update={"max_transcript_bytes": 12_000})
    save = RunStore.save_continuation

    def stop_after_checkpoint(store, value, **options):
        save(store, value, **options)
        if value.checkpoints:
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(RunStore, "save_continuation", stop_after_checkpoint)
        with pytest.raises(Crash):
            runtime.run(OBJECTIVE, **args)
    runtime.shutdown()
    resumed, model, _, _ = make([*(missing(project, f"later-{index}") for index in range(4)), DONE], compaction=True)
    resumed.limits = runtime.limits
    result = resumed.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL, result.message
    assert len(model.requests) == 2 and len(result.settled_calls) == 6


def check(project, script, identity):
    return call("project.verify", {"project_path": str(project), "kind": "test", "executable": sys.executable,
        "arguments": ["-c", script], "timeout_seconds": 30}, identity)


@pytest.mark.parametrize("capability,reason", [("shell.run", "exit code 3"), ("project.verify", "check did not pass")])
def test_command_that_keeps_failing_stops_even_when_its_output_differs(task, capability, reason):
    make, project = task
    propose = (lambda identity: shell(project, "Get-Date -Format o; exit 3", identity)) if capability == "shell.run" else (
        lambda identity: check(project, "import time; print(time.time_ns()); raise SystemExit(3)", identity))
    runtime, model, args, _ = make([*(propose(f"run-{index}") for index in range(8)), DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.REPEATED_CALL, result.message
    assert len(model.requests) == 6 and reason in result.message
    assert len({item.result.output["output"] for item in result.settled_calls}) == 6


def test_failing_check_may_run_after_every_new_edit(task):
    make, project = task
    replies = []
    for index in range(7):
        replies += [path_call("filesystem.write_text", project / "code.py", f"write-{index}", text=f"attempt = {index}"),
                    check(project, "raise SystemExit(1)", f"check-{index}")]
    runtime, model, args, _ = make([*replies, DONE])
    result = runtime.run(OBJECTIVE, **args)
    assert result.status == AgentRunStatus.COMPLETED, result.message
    assert len(model.requests) == 15 and not any(guidance(request) for request in model.requests)


@pytest.mark.parametrize("arguments,output,expected", [
    ({"command": "build"}, {"command_succeeded": False, "running": True, "exit_code": None, "stop_reason": None}, None),
    ({"command": "build"}, {"command_succeeded": False, "exit_code": None, "stop_reason": "timed_out"}, "timed out"),
    ({"command": "build"}, {"command_succeeded": False, "exit_code": 1, "stop_reason": "exited"}, "exit code 1"),
    ({"command": "build"}, {"command_succeeded": True, "exit_code": 0, "stop_reason": None}, None),
    ({"action": "status", "session_id": "job"}, {"command_succeeded": False, "exit_code": 1, "stop_reason": "exited"}, None),
])
def test_only_finished_unsuccessful_commands_count_as_failures(arguments, output, expected):
    proposal = ModelCapabilityCall(provider_call_id="run", capability="shell.run", arguments=arguments)
    assert failure_reason(proposal, CapabilityResult(call_id="run", capability="shell.run", success=True, duration_ms=1,
                                                     output=output)) == expected
