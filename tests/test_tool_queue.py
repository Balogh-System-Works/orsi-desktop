"""Synthetic, independent workspaces sharing one Desktop tool executor."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from time import monotonic, sleep

import pytest

from app.capabilities.contracts import CapabilityErrorCode as Code, CapabilityExecutionError, PermissionClass as Permission
from app.capabilities.filesystem_copy import FilesystemCopyCapability
from app.capabilities.filesystem_move import FilesystemMoveCapability
from app.capabilities.filesystem_write_text import FilesystemWriteTextCapability
from app.capabilities.shell_run import ShellRunCapability
from app.execution.audit import CapabilityCrashJournal, CallLifecycleState, JournaledCapabilityExecutor
from app.execution.executor import CapabilityExecutor
from app.execution.resources import resources_for
from app.runtime.cancellation import CancellationSource
from app.security.permissions import prepare_capability_call
from app.security.write_policy import HostWritePolicy
from tests.test_capability_executor import RecordingCapability, ask, allow, context


class Probe(RecordingCapability):
    timeout_seconds = 15

    def __init__(self, path, permission=Permission.WRITE, *, hold=False):
        super().__init__()
        self.path, self.permission = path, permission
        self.started, self.queued, self.release = Event(), Event(), Event()
        self.events = []
        if not hold:
            self.release.set()

    def permission_resource(self, arguments, context):
        return self.path

    def prepare(self, key, cancellation=None):
        ctx = replace(context(self.path.parent, call_id=key, cancellation=cancellation),
                      session_id="session-" + key, queue_observer=self.on_queue)
        return prepare_capability_call(self, {"value": key}, ctx)

    def on_queue(self, key):
        self.events.append(key)
        self.queued.set()

    def execute(self, arguments, ctx):
        self.started.set()
        while not self.release.wait(.02):
            ctx.cancellation.raise_if_cancelled()
        return super().execute(arguments, ctx)


def journal_call(wrapped, call):
    approval = ask(call)
    wrapped.journal.record_prepared(call)
    wrapped.journal.record_authorization(call, approval)
    return wrapped.execute(call, approval)


def test_six_native_commands_overlap_and_finish_in_separate_folders(tmp_path):
    wrapped = JournaledCapabilityExecutor(CapabilityExecutor(), CapabilityCrashJournal(tmp_path / "log.json"))
    tool = ShellRunCapability()
    folders = [tmp_path / f"task-{i}" for i in range(6)]
    calls = []
    for folder in folders:
        folder.mkdir()
        ctx = replace(context(tmp_path, call_id=folder.name), session_id=folder.name)
        calls.append(prepare_capability_call(tool, {"workdir": str(folder), "command": (
            "Set-Content -LiteralPath ready.txt -Value ready\n"
            "for ($i=0; $i -lt 400; $i++) { if (Test-Path -LiteralPath release.txt) { exit 0 }; "
            "Start-Sleep -Milliseconds 50 }\nexit 1")}, ctx))
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(journal_call, wrapped, call) for call in calls]
        try:
            end = monotonic() + 15
            while not all((path / "ready.txt").exists() for path in folders) and monotonic() < end:
                for future in futures:
                    if future.done():
                        pytest.fail(str(future.result().error))
                sleep(.05)
            assert all((path / "ready.txt").exists() for path in folders)
            assert all(row.state == CallLifecycleState.RUNNING for row in wrapped.journal.records)
        finally:
            for path in folders:
                (path / "release.txt").touch()
            tool.shutdown()
        for future in futures:
            result = future.result(timeout=10)
            assert result.success and result.output["exit_code"] == 0
    assert len(wrapped.journal.records) == 6
    assert all(row.state == CallLifecycleState.COMPLETED for row in wrapped.journal.records)


@pytest.mark.parametrize("permission", [Permission.WRITE, Permission.READ])
def test_eight_independent_writers_or_shared_readers(tmp_path, permission):
    executor = CapabilityExecutor()
    probes = [Probe(tmp_path / (f"{i}.txt" if permission == Permission.WRITE else "shared.txt"),
                    permission, hold=True) for i in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        calls = [probe.prepare(f"tool-{i}") for i, probe in enumerate(probes)]
        futures = [pool.submit(executor.execute, call, ask(call)) for call in calls]
        try:
            assert all(probe.started.wait(3) and not probe.events for probe in probes)
        finally:
            for probe in probes:
                probe.release.set()
        assert all(future.result().success for future in futures)


def test_waiting_writer_precedes_later_reader_but_unrelated_work_passes(tmp_path):
    executor = CapabilityExecutor()
    folder = tmp_path / "task"
    folder.mkdir()
    reader = Probe(folder / "nested.txt", Permission.READ, hold=True)
    writer = Probe(folder, Permission.EXECUTE, hold=True)
    later = Probe(reader.path, Permission.READ)
    sibling = Probe(tmp_path / "task-other")
    a, b, c, d = [probe.prepare(key) for probe, key in zip((reader, writer, later, sibling), "abcd")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            first = pool.submit(executor.execute, a, allow(a))
            assert reader.started.wait(3)
            second = pool.submit(executor.execute, b, ask(b))
            assert writer.queued.wait(3)
            assert executor.execute(b, ask(b)).error.code == Code.CALL_REPLAYED
            third = pool.submit(executor.execute, c, allow(c))
            assert later.queued.wait(3)
            assert pool.submit(executor.execute, d, ask(d)).result(timeout=3).success
            reader.release.set()
            assert first.result(timeout=3).success
            assert writer.started.wait(3) and not later.started.is_set()
        finally:
            reader.release.set()
            writer.release.set()
        assert second.result().success and third.result().success
    assert writer.events == ["b"] and later.events == ["c"]


@pytest.mark.parametrize("shutdown", [False, True])
def test_waiting_call_is_authorized_but_never_runs_after_cancel(tmp_path, shutdown):
    executor = CapabilityExecutor()
    wrapped = JournaledCapabilityExecutor(executor, CapabilityCrashJournal(tmp_path / "log.json"))
    owner = Probe(tmp_path / "same.txt", hold=True)
    waiting = Probe(owner.path)
    cancel = CancellationSource()
    a, b = owner.prepare("first"), waiting.prepare("second", cancel.token)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(executor.execute, a, ask(a))
            assert owner.started.wait(3)
            next_call = pool.submit(journal_call, wrapped, b)
            assert waiting.queued.wait(3)
            assert wrapped.journal.get("second").state == CallLifecycleState.AUTHORIZED
            if shutdown:
                executor.shutdown()
            else:
                cancel.cancel()
            assert next_call.result(timeout=3).error.code == Code.CANCELLED
            assert wrapped.journal.get("second").state == CallLifecycleState.CANCELLED
            assert not waiting.started.is_set()
        finally:
            owner.release.set()
        assert first.result().success == (not shutdown)


def test_transfer_claims_cover_source_and_destination(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    policy = HostWritePolicy(root)
    source, dest = tmp_path / "source.txt", tmp_path / "dest.txt"
    source.write_text("test")
    args = {"source_path": str(source), "destination_path": str(dest), "on_collision": "fail"}
    copy, move = [resources_for(prepare_capability_call(cls(policy), args, context(tmp_path)))
                  for cls in (FilesystemCopyCapability, FilesystemMoveCapability)]
    read = resources_for(Probe(source, Permission.READ).prepare("read"))
    assert not copy.conflicts(read) and move.conflicts(read)
    for path in (source, dest):
        write = resources_for(Probe(path).prepare("write"))
        assert copy.conflicts(write) and move.conflicts(write)
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(source)
    assert copy.conflicts(resources_for(Probe(alias).prepare("alias")))


def test_unknown_outcome_blocks_waiter_before_dispatch(tmp_path):
    class Interrupted(Probe):
        def execute(self, arguments, ctx):
            super().execute(arguments, ctx)
            raise CapabilityExecutionError(Code.OUTCOME_UNKNOWN, "Synthetic uncertain outcome")

    wrapped = JournaledCapabilityExecutor(CapabilityExecutor(), CapabilityCrashJournal(tmp_path / "log.json"))
    owner = Interrupted(tmp_path / "shared.txt", hold=True)
    waiting = Probe(owner.path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(journal_call, wrapped, owner.prepare("first"))
            assert owner.started.wait(3)
            second = pool.submit(journal_call, wrapped, waiting.prepare("second"))
            assert waiting.queued.wait(3)
        finally:
            owner.release.set()
        assert first.result().error.code == Code.OUTCOME_UNKNOWN
        assert second.result().error.code == Code.PERMISSION_DENIED
    assert wrapped.journal.get("second").state == CallLifecycleState.DENIED
    assert [row.call_id for row in wrapped.journal.review_required] == ["first"]
    assert not waiting.started.is_set()


def test_stale_approval_does_not_overwrite_new_content_after_wait(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    path = tmp_path / "target.txt"
    owner = Probe(path, hold=True)
    a = owner.prepare("owner")
    queued = Event()
    ctx = replace(context(tmp_path, call_id="writer"), queue_observer=lambda _: queued.set())
    b = prepare_capability_call(FilesystemWriteTextCapability(HostWritePolicy(root)),
                                {"path": str(path), "text": "replacement"}, ctx)
    executor = CapabilityExecutor()
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(executor.execute, a, ask(a))
            assert owner.started.wait(3)
            second = pool.submit(executor.execute, b, ask(b))
            assert queued.wait(3)
            path.write_text("created during wait")
        finally:
            owner.release.set()
        assert first.result().success
        assert second.result().error.code == Code.PERMISSION_DENIED
    assert path.read_text() == "created during wait"
