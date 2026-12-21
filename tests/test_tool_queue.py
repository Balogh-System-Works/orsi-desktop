"""Synthetic concurrent work in shared and separate directories on one Desktop executor."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from app.capabilities.contracts import CapabilityErrorCode as Code, CapabilityExecutionError, PermissionClass as Permission
from app.capabilities.filesystem_copy import FilesystemCopyCapability
from app.capabilities.filesystem_edit_text import FilesystemEditTextCapability
from app.capabilities.filesystem_move import FilesystemMoveCapability
from app.capabilities.filesystem_read_text import FilesystemReadTextCapability
from app.capabilities.filesystem_trash import FilesystemTrashCapability
from app.capabilities.filesystem_write_text import FilesystemWriteTextCapability
from app.capabilities.shell_run import ShellRunCapability
from app.capabilities.web import WebAccess, WebSearchCapability
from app.execution.audit import CapabilityCrashJournal, CallLifecycleState, JournaledCapabilityExecutor
from app.execution.executor import CapabilityExecutor
from app.execution.resources import resources_for
from app.runtime.cancellation import CancellationSource
from app.security.permissions import prepare_capability_call
from app.security.write_policy import HostWritePolicy
from app.settings.web import WebSearchSettings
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


@pytest.mark.parametrize("shared", [True, False])
def test_six_native_commands_overlap_and_finish(tmp_path, shared):
    wrapped = JournaledCapabilityExecutor(CapabilityExecutor(), CapabilityCrashJournal(tmp_path / "log.json"))
    tool = ShellRunCapability()
    calls, ready, queued = [], [], []
    for i in range(6):
        folder = tmp_path / ("shared" if shared else f"task-{i}")
        folder.mkdir(exist_ok=True)
        ready.append(folder / f"ready-{i}.txt")
        ctx = replace(context(tmp_path, call_id=f"task-{i}"), session_id=f"task-{i}", queue_observer=queued.append)
        calls.append(prepare_capability_call(tool, {"workdir": str(folder), "command": (
            f"Set-Content -LiteralPath ready-{i}.txt -Value ready\n"
            "for ($i=0; $i -lt 400; $i++) { if (Test-Path -LiteralPath release.txt) { exit 0 }; "
            "Start-Sleep -Milliseconds 50 }\nexit 1")}, ctx))
    with ThreadPoolExecutor(max_workers=7) as pool:
        futures = [pool.submit(journal_call, wrapped, call) for call in calls]
        try:
            end = monotonic() + 15
            while not all(path.exists() for path in ready) and monotonic() < end:
                assert not queued
                for future in futures:
                    if future.done():
                        pytest.fail(str(future.result().error))
                sleep(.05)
            assert all(path.exists() for path in ready) and not queued
            assert all(row.state == CallLifecycleState.RUNNING for row in wrapped.journal.records)
            if shared:
                root = tmp_path / "app"
                root.mkdir()
                target = str(ready[0].parent / "notes.txt")
                writer = replace(context(tmp_path, call_id="create"), session_id="create", queue_observer=queued.append)
                reader = replace(writer, call_id="inspect", session_id="inspect")
                create = prepare_capability_call(FilesystemWriteTextCapability(HostWritePolicy(root)),
                                                 {"path": target, "text": "ready"}, writer)
                assert pool.submit(journal_call, wrapped, create).result(timeout=4).success
                inspect = prepare_capability_call(FilesystemReadTextCapability(), {"path": target}, reader)
                result = pool.submit(wrapped.execute_read, inspect, ask(inspect)).result(timeout=4)
                assert result.success and result.output["text"] == "ready"
                assert not queued and all(not job.done() for job in futures)
        finally:
            for folder in {path.parent for path in ready}:
                (folder / "release.txt").touch()
            tool.shutdown()
        for future in futures:
            result = future.result(timeout=10)
            assert result.success and result.output["exit_code"] == 0
    assert len(wrapped.journal.records) == (7 if shared else 6)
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


def test_same_file_writers_keep_order_while_readers_and_siblings_pass(tmp_path):
    executor = CapabilityExecutor()
    folder = tmp_path / "task"
    folder.mkdir()
    owner = Probe(folder / "nested.txt", hold=True)
    writer = Probe(owner.path, hold=True)
    later = Probe(owner.path)
    sibling = Probe(folder / "other.txt")
    reader = Probe(owner.path, Permission.READ)
    a, b, c, d, e = [probe.prepare(key) for probe, key in zip((owner, writer, later, sibling, reader), "abcde")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            first = pool.submit(executor.execute, a, ask(a))
            assert owner.started.wait(3)
            second = pool.submit(executor.execute, b, ask(b))
            assert writer.queued.wait(3)
            assert executor.execute(b, ask(b)).error.code == Code.CALL_REPLAYED
            third = pool.submit(executor.execute, c, ask(c))
            assert later.queued.wait(3)
            assert pool.submit(executor.execute, d, ask(d)).result(timeout=3).success
            assert pool.submit(executor.execute, e, allow(e)).result(timeout=3).success
            assert not sibling.events and not reader.events
            owner.release.set()
            assert first.result(timeout=3).success
            assert writer.started.wait(3) and not later.started.is_set()
        finally:
            owner.release.set()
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


def test_shared_folder_only_second_editor_waits(tmp_path, monkeypatch):
    import app.capabilities.filesystem_edit_text as editor

    root = tmp_path / "app"
    root.mkdir()
    policy = HostWritePolicy(root)
    target, sibling = tmp_path / "target.txt", tmp_path / "new.txt"
    target.write_text("before")
    editing, waiting, searching, release = Event(), Event(), Event(), Event()
    queued = []
    executor = CapabilityExecutor()
    publish = editor.atomic_write_text_file

    def hold_edit(*args, **kwargs):
        editing.set()
        assert release.wait(10)
        return publish(*args, **kwargs)

    def search(request, *, timeout, cancellation):
        searching.set()
        assert release.wait(10)
        return {"results": [], "status": "no_results", "content_is_untrusted": True}

    def on_queue(key):
        queued.append(key)
        waiting.set()

    def run(key, tool, **args):
        ctx = replace(context(tmp_path, call_id=key), session_id=key, queue_observer=on_queue)
        call = prepare_capability_call(tool, args, ctx)
        return executor.execute(call, ask(call))

    monkeypatch.setattr(editor, "atomic_write_text_file", hold_edit)
    monkeypatch.setattr(FilesystemEditTextCapability, "timeout_seconds", 15)
    monkeypatch.setattr("app.capabilities.web.run_web_worker", search)
    web = WebSearchCapability(WebAccess(SimpleNamespace(mode="cloud"), WebSearchSettings()))
    edit = FilesystemEditTextCapability(policy)
    with ThreadPoolExecutor(max_workers=6) as pool:
        try:
            first = pool.submit(run, "first", edit, path=str(target), old_text="before", new_text="first")
            assert editing.wait(3)
            second = pool.submit(run, "second", edit, path=str(target), old_text="before", new_text="second")
            assert waiting.wait(3)
            research = pool.submit(run, "research", web, query="public fixture")
            assert searching.wait(3)
            creating = pool.submit(run, "create", FilesystemWriteTextCapability(policy), path=str(sibling), text="new")
            reading = pool.submit(run, "inspect", FilesystemReadTextCapability(), path=str(target))
            assert reading.result(timeout=3).output["text"] == "before"
            assert creating.result(timeout=3).success
            check = pool.submit(run, "check", FilesystemReadTextCapability(), path=str(sibling))
            assert check.result(timeout=3).output["text"] == "new"
            assert not any(job.done() for job in (first, second, research))
        finally:
            release.set()
        assert research.result().success and first.result().success
        assert second.result().error.code == Code.PERMISSION_DENIED
    assert queued == ["second"]
    assert target.read_text() == "first"


def test_replacement_during_staging_is_preserved(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    target, competing = tmp_path / "target.txt", tmp_path / "other.txt"
    target.write_text("before")
    competing.write_text("command")
    tool = FilesystemWriteTextCapability(HostWritePolicy(root))
    call = prepare_capability_call(tool, {"path": str(target), "text": "replacement"}, context(tmp_path))
    sync = os.fsync

    def replace_during_sync(fd):
        sync(fd)
        competing.replace(target)

    monkeypatch.setattr(os, "fsync", replace_during_sync)
    result = CapabilityExecutor().execute(call, ask(call))
    assert result.error.code == Code.PERMISSION_DENIED
    assert target.read_text() == "command"
    assert not list(tmp_path.glob(".orsi-write-*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="Windows rename must reject a competing create")
def test_concurrent_create_at_publication_is_preserved(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    target = tmp_path / "new.txt"
    tool = FilesystemWriteTextCapability(HostWritePolicy(root))
    call = prepare_capability_call(tool, {"path": str(target), "text": "replacement"}, context(tmp_path))
    rename = os.rename

    def competing_create(source, destination):
        if destination == target:
            target.write_text("command")
        return rename(source, destination)

    monkeypatch.setattr(os, "rename", competing_create)
    result = CapabilityExecutor().execute(call, ask(call))
    assert result.error.code == Code.PERMISSION_DENIED
    assert target.read_text() == "command"
    assert not list(tmp_path.glob(".orsi-write-*.tmp"))


def test_removing_empty_directory_conflicts_only_with_its_own_entries(tmp_path):
    root, folder = tmp_path / "app", tmp_path / "empty"
    root.mkdir()
    folder.mkdir()
    tool = FilesystemTrashCapability(HostWritePolicy(root))
    removal = resources_for(prepare_capability_call(tool, {"path": str(folder)}, context(tmp_path)))
    child = resources_for(Probe(folder / "new.txt").prepare("create"))
    assert removal.conflicts(child) and child.conflicts(removal)
    assert not removal.conflicts(resources_for(Probe(tmp_path / "other.txt").prepare("other")))
    assert not removal.conflicts(resources_for(Probe(folder, Permission.READ).prepare("inspect")))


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
    assert not copy.conflicts(read) and not move.conflicts(read)
    source_write = resources_for(Probe(source).prepare("write"))
    dest_write = resources_for(Probe(dest).prepare("write"))
    assert not copy.conflicts(source_write) and move.conflicts(source_write)
    assert copy.conflicts(dest_write) and move.conflicts(dest_write)
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(source)
    alias_write = resources_for(Probe(alias).prepare("alias"))
    assert move.conflicts(alias_write) and source_write.conflicts(alias_write)
    assert not copy.conflicts(alias_write)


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
