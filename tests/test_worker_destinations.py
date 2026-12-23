"""Host folder identity and disposable worker profiles across real agent runs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Lock
from time import monotonic, sleep

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.capabilities import project_verification as worker
from app.capabilities.contracts import CapabilityErrorCode, CapabilityExecutionError
from app.inference.protocol import ModelResponse
from app.runtime.process_environment import is_worker_home
from app.security import host_access
from app.security.host_access import HostAccessPolicy
from app.security.tool_result_paths import ToolResultPaths
from app.security.write_policy import HostWritePolicy
from app.settings.agent import AgentFeatureConfig
from tests.test_t3_inspection_followthrough import SnapshotReplay
from tests.test_t3_orchestration import call


FOLDERS = ("Desktop", "Documents", "Downloads")


@pytest.fixture
def host(tmp_path, monkeypatch):
    from win32com.shell import shell, shellcon

    app, home, redirected = tmp_path / "application", tmp_path / "home", tmp_path / "Redirected folders"
    app.mkdir()
    home.mkdir()
    for folder in FOLDERS:
        (redirected / folder).mkdir(parents=True)
        (home / folder).mkdir()
    folders = {getattr(shell, "FOLDERID_" + name): name for name in FOLDERS}

    def lookup(folder_id, flags, token):
        assert flags == shellcon.KF_FLAG_DONT_VERIFY and token is None
        return str(redirected / folders[folder_id])

    monkeypatch.setattr(shell, "SHGetKnownFolderPath", lookup)
    policy = HostAccessPolicy.full_local(application_root=app, user_home=home, acknowledged=True,
                                         use_windows_known_folders=True)
    return app, policy, redirected


def test_known_folder_resolution_preserves_explicit_paths_and_selected_scope(host, monkeypatch):
    app, policy, redirected = host
    for folder in FOLDERS:
        literal = policy.user_home / folder
        assert policy.resolve_read(str(literal)).resolved == literal
        assert policy.resolve_read(folder.upper() + "/child").resolved == redirected / folder / "child"
    assert policy.resolve_read("Desktop2").resolved == policy.user_home / "Desktop2"
    assert policy.resolve_read(".").resolved == policy.user_home
    monkeypatch.setattr(host_access, "_windows_user_folder", lambda _: pytest.fail("unexpected host lookup"))
    assert HostAccessPolicy.portable_root(app).resolve_read("Desktop").resolved == app / "Desktop"
    scoped = replace(policy, workspace_root=app)
    assert scoped.resolve_read("Desktop").resolved == app / "Desktop"
    with pytest.raises(CapabilityExecutionError):
        scoped.resolve_read(str(redirected / "Desktop"))


@pytest.mark.parametrize("target", [r"\\example.invalid\share", r"\\?\C:\private", r"C:relative"])
def test_redirect_cannot_grant_network_device_or_drive_relative_access(host, monkeypatch, target):
    _, policy, _ = host
    monkeypatch.setattr(host_access, "_windows_user_folder", lambda _: Path(target))
    with pytest.raises(CapabilityExecutionError) as failure:
        policy.resolve_read("Documents")
    assert failure.value.code == CapabilityErrorCode.PERMISSION_DENIED


def test_missing_windows_mapping_never_falls_back_to_a_guessed_folder(host, monkeypatch):
    from win32com.shell import shell

    def unavailable(*args):
        raise OSError("unavailable")

    _, policy, _ = host
    monkeypatch.setattr(shell, "SHGetKnownFolderPath", unavailable)
    with pytest.raises(CapabilityExecutionError) as failure:
        policy.resolve_read("Desktop")
    assert failure.value.code == CapabilityErrorCode.INACCESSIBLE


def test_known_folder_cannot_turn_a_junction_into_an_approved_destination(host):
    import _winapi

    app, policy, redirected = host
    junction = redirected / "Desktop" / "link"
    destination = redirected / "Documents"
    _winapi.CreateJunction(str(destination), str(junction))
    try:
        with pytest.raises(CapabilityExecutionError, match="redirected"):
            policy.resolve_read("Desktop/link")
        with pytest.raises(CapabilityExecutionError, match="redirected"):
            HostWritePolicy(app).resolve_new_directory(str(junction / "child"))
        assert not (destination / "child").exists()
    finally:
        junction.rmdir()


def test_protected_redirects_and_plain_appdata_stay_denied(host):
    app, policy, redirected = host
    protected = redirected / "Desktop"
    with pytest.raises(CapabilityExecutionError):
        replace(policy, protected_roots=(protected,)).resolve_read("Desktop")
    with pytest.raises(CapabilityExecutionError):
        policy.resolve_read("Desktop/../Documents")
    with pytest.raises(CapabilityExecutionError):
        policy.resolve_read("Desktop/D:elsewhere")
    with pytest.raises(CapabilityExecutionError, match="protected") as failure:
        HostWritePolicy(app).resolve_text_file(str(policy.user_home / "AppData" / "note.txt"))
    assert "worker" not in str(failure.value)


@pytest.mark.parametrize("prefix", ["orsi-worker-home-", "orsi-shell-home-"])
def test_worker_profile_is_never_an_authorized_destination(host, prefix):
    app, policy, _ = host
    stale = policy.user_home / "AppData/Local/Temp" / (prefix + "0a9b_cde") / "Desktop"
    assert is_worker_home(str(stale).upper().replace("\\", "/"))
    assert not is_worker_home(policy.user_home / "Desktop" / (prefix + "0a9b_cde"))
    for resolve in (policy.resolve_read, HostWritePolicy(app).resolve_new_directory,
                    HostWritePolicy(app).resolve_text_file):
        with pytest.raises(CapabilityExecutionError, match="filesystem.stat") as failure:
            resolve(str(stale / "runner.py"))
        assert failure.value.code == CapabilityErrorCode.PERMISSION_DENIED
    paths = ToolResultPaths("thread")
    projected = paths.result({"capability": "shell.run", "output": {"output": str(stale)}})
    assert projected["output"]["output"] == "[disposable worker profile]"


def _responses(folder, label, cloud):
    refs = {}

    def create(messages):
        result = messages[-1]["result"]["output"]
        parent = result["path"]
        assert result["type"] == "directory" and parent.startswith("local-path:") == cloud
        return call("filesystem.mkdir", {"path": parent + "/" + label}, "mkdir")

    def write(messages):
        refs["folder"] = messages[-1]["result"]["output"]["path"]
        script = (
            "from pathlib import Path\n"
            "from time import monotonic, sleep\n"
            "Path('running').touch()\n"
            "until = monotonic() + 20\n"
            "while not Path('ready').exists():\n"
            "    assert monotonic() < until\n"
            "    sleep(.03)\n"
            f"Path('result.txt').write_text('{label}', encoding='utf-8')\n"
            "print(Path.home())\n"
        )
        return call("filesystem.write_text", {"path": refs["folder"] + "/runner.py", "text": script}, "write")

    def launch(messages):
        assert messages[-1]["result"]["success"]
        return call("shell.run", {"workdir": refs["folder"], "shell": "cmd",
                                   "command": '"%ORSI_APP_PYTHON%" -I -B runner.py'}, "run")

    def verify(messages):
        output = messages[-1]["result"]["output"]
        assert output["command_succeeded"] and "filesystem.stat" in output["worker_profile_notice"]
        if cloud:
            assert "orsi-worker-home-" not in output["output"]
        return call("filesystem.read_text", {"path": refs["folder"] + "/result.txt"}, "verify")

    def finish(messages):
        assert messages[-1]["result"]["output"]["text"] == label
        return ModelResponse.text("Verified " + label)

    def recover(messages):
        denial = messages[-1]["result"]
        assert denial["error"]["code"] == "permission_denied"
        assert "disposable worker profile" in denial["error"]["message"]
        return call("filesystem.stat", {"path": folder}, "stat")

    stale = rf"C:\Users\fixture\AppData\Local\Temp\orsi-worker-home-abcdefgh\{folder}\{label}\runner.py"
    return [call("filesystem.write_text", {"path": stale, "text": "never"}, "stale"),
            recover, create, write, launch, verify, finish]


def test_six_workflows_recover_into_their_approved_host_folders(host, monkeypatch):
    app, policy, redirected = host
    config = AgentFeatureConfig(full_local_read_enabled=True, filesystem_stat_enabled=True,
                                filesystem_mkdir_enabled=True, filesystem_write_text_enabled=True,
                                filesystem_read_text_enabled=True, shell_run_enabled=True)
    original = worker.start_owned_process
    live = {}
    lock = Lock()

    def release():
        assert len(live) == 6 and all(process.poll() is None for process in live.values())
        for folder in live:
            (folder / "ready").touch()

    ready = Barrier(6, action=release, timeout=16)

    def observe(command, **kwargs):
        process = original(command, **kwargs)
        try:
            cwd = kwargs["cwd"]
            deadline = monotonic() + 12
            while not (cwd / "running").exists():
                assert process.poll() is None and monotonic() < deadline
                sleep(.02)
            with lock:
                live[cwd] = process
            ready.wait()
            return process
        except BaseException:
            process.close()
            raise

    monkeypatch.setattr(worker, "start_owned_process", observe)
    sessions = []
    with ExitStack() as stack:
        for i in range(6):
            folder, label = FOLDERS[i % 3], f"BENCH-{i:02}-Compute"
            model = SnapshotReplay(_responses(folder, label, i < 3))
            model.mode = "cloud" if i < 3 else "local"
            runtime = build_agent_runtime(model, config=config, portable_root=app, state_directory=app / "state",
                host_access_policy=policy, workstation_agent=sessions[0][0] if sessions else None)
            stack.callback(runtime.shutdown)
            sessions.append((runtime, model, folder, label))
            assert runtime.executor is sessions[0][0].executor

        def run(session):
            runtime, model, folder, label = session
            target = redirected / folder / label
            approvals = []
            resources = {"filesystem.mkdir": target, "filesystem.write_text": target / "runner.py",
                         "shell.run": target}

            def approve(record):
                approvals.append(record.capability)
                runtime.resolve_approval(record.approval_id, record.resource == str(resources[record.capability]))

            runtime.set_approval_requester(approve)
            outcome = runtime.run([{"role": "user", "content": f"Create and run {label} in {folder}."}],
                session_id=label, turn_id="turn-1", portable_root=app, host_access_policy=policy,
                allowed_read_roots=policy.permission_roots())
            receipts = [item.result for item in outcome.settled_calls]
            assert outcome.status == AgentRunStatus.COMPLETED, [(r.capability, r.error) for r in receipts]
            assert approvals == list(resources)
            assert len(receipts) == 6 and all(r.success for r in receipts[1:])
            assert receipts[1].output["path"] == str(target.parent)
            assert receipts[4].output["owned_processes_released"]
            assert (target / "result.txt").read_text() == label
            assert not (policy.user_home / folder / label).exists()
            guidance = model.requests[0][0][0]["content"]
            assert "disposable worker locations" in guidance and '"desktop":' not in guidance
            assert "first call filesystem.stat" in guidance and '{"path":"Desktop"}' in guidance
            if model.mode == "cloud":
                assert str(redirected) not in repr(model.requests).replace("\\\\", "\\")
            return Path(receipts[4].output["output"].strip())

        with ThreadPoolExecutor(6) as pool:
            homes = list(pool.map(run, sessions))
        assert len(set(homes)) == 6 and all(is_worker_home(p) and not p.exists() for p in homes)
        assert len({p.pid for p in live.values()}) == 6


def test_cloud_projection_masks_only_worker_homes_inside_custom_temp(tmp_path, monkeypatch):
    from app.runtime import process_environment

    temp = tmp_path / "space {fixture}"
    monkeypatch.setattr(process_environment, "gettempdir", lambda: str(temp))
    path = temp / "orsi-worker-home-1234_def"
    record = {"capability": "shell.run", "output": {"output": f"fixture\n{path}\nfinished"}}
    masked = ToolResultPaths("projection").result(record)
    assert masked["output"]["output"] == "fixture\n[disposable worker profile]\nfinished"
    recalled = ToolResultPaths("projection").result({"settled_receipts": [record]})
    assert recalled["settled_receipts"] == [masked]
    assert str(path) in record["output"]["output"]
    assert is_worker_home(path / "Documents")
    with pytest.raises(CapabilityExecutionError, match="disposable worker profile"):
        HostWritePolicy(tmp_path).resolve_new_directory(str(path / "Desktop"))


def test_background_home_is_labeled_and_never_accepted_as_workdir(host):
    from app.capabilities.shell_run import ShellRunCapability, ShellRunArguments
    from tests.test_filesystem_read_text import context

    app, policy, _ = host
    runtime = ShellRunCapability()
    try:
        args = dict(command="echo %USERPROFILE%", workdir=str(app), shell="cmd", background=True, yield_time_ms=5000)
        ctx = replace(context(app), host_access_policy=policy)
        parsed = runtime.validate_arguments(args)
        result = runtime.invoke(args, replace(ctx, authorized_resource=str(app),
            authorized_resource_identity=runtime.permission_resource_identity(parsed, ctx)))
        assert result.success, result.error
        output = result.output
        assert output["command_succeeded"] and "worker_profile_notice" in output
        assert output["output_next_offset"] == len(output["output"].encode())
        path = output["output"].strip()
        assert "orsi-shell-home-" in path and is_worker_home(path)
        with pytest.raises(CapabilityExecutionError, match="disposable worker profile"):
            runtime.permission_resource(ShellRunArguments(command="echo test", workdir=path), ctx)
    finally:
        runtime.shutdown()


def test_denial_of_corrected_destination_does_not_retry_or_redirect(host):
    app, policy, redirected = host
    model = SnapshotReplay([call("filesystem.stat", {"path": "Desktop"}, "stat"),
        lambda messages: call("filesystem.mkdir",
            {"path": messages[-1]["result"]["output"]["path"] + "/Declined"}, "create"),
        ModelResponse.text("Folder creation was declined.")])
    runtime = build_agent_runtime(model, config=AgentFeatureConfig(full_local_read_enabled=True,
        filesystem_stat_enabled=True, filesystem_mkdir_enabled=True), portable_root=app,
        state_directory=app / "state", host_access_policy=policy)
    approvals = []

    def decline(record):
        approvals.append(record.resource)
        runtime.resolve_approval(record.approval_id, False)

    runtime.set_approval_requester(decline)
    try:
        result = runtime.run([{"role": "user", "content": "Create Declined on Desktop."}],
            session_id="decline", turn_id="turn", portable_root=app, host_access_policy=policy,
            allowed_read_roots=policy.permission_roots())
        assert approvals == [str(redirected / "Desktop/Declined")]
        assert len(result.settled_calls) == 2 and not result.settled_calls[-1].result.success
        assert not (redirected / "Desktop/Declined").exists()
        assert not (policy.user_home / "Desktop/Declined").exists()
    finally:
        runtime.shutdown()
