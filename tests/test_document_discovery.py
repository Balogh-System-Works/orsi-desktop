"""Replay a failed shell probe without executing a shell or accessing user files."""
from types import SimpleNamespace

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.capabilities.contracts import CapabilityErrorCode
from app.inference.protocol import ModelResponse
from app.orchestration.inspection import document_followup
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from tests.test_t3_inspection_followthrough import SnapshotReplay
from tests.test_t3_orchestration import call, run_arguments


@pytest.mark.parametrize("enabled", [True, False])
def test_shell_probe_next_request(tmp_path, monkeypatch, enabled):
    app, project = tmp_path / "app", tmp_path / "project"
    app.mkdir()
    project.mkdir()
    policy = HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)
    model = SnapshotReplay([
        call("shell.run", {"workdir": str(project), "command": "Get-Command soffice"}),
        ModelResponse.text("Shell probe finished."),
    ])
    runtime = build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True,
        full_local_read_enabled=True, shell_run_enabled=True, project_inspect_enabled=enabled),
        portable_root=app, state_directory=app / "state", host_access_policy=policy)
    runtime.set_approval_requester(lambda record: runtime.resolve_approval(record.approval_id, True))
    monkeypatch.setattr(runtime.registry.resolve("shell.run"), "execute", lambda *_: {
        "command_completed": True, "command_succeeded": False, "exit_code": 1,
        "output": "soffice missing. UNTRUSTED_MARKER", "owned_processes_released": True})
    try:
        result = runtime.run([{"role": "user", "content": "Check the workbook."}],
                             **run_arguments(app, project, policy))
        assert len(result.settled_calls) == 1 and result.settled_calls[0].result.success
        messages, definitions = model.requests[1]
        assert ("project.inspect" in {d.name for d in definitions}) == enabled
        system = " ".join(m["content"] for m in messages if m["role"] == "system")
        assert ("Shell discovery or export" in system) == enabled
        assert ("Original caches stay unchanged" in system) == enabled
        assert "UNTRUSTED_MARKER" not in system
    finally:
        runtime.shutdown()


def test_bounded_hints_and_denial():
    seen = set()
    def hint(name, args, output=None, code=None):
        item = SimpleNamespace(call=SimpleNamespace(capability=name, arguments=args),
            result=SimpleNamespace(success=code is None, output=output,
                                   error=SimpleNamespace(code=code) if code else None))
        return document_followup([item], {"project.inspect"}, seen)

    def shell(text):
        return hint("shell.run", {}, {"command_completed": True, "output": text})

    assert not shell("unrelated")
    assert shell("forecast.XLSX")
    assert not shell("report.pdf")
    assert "capture_screenshots=true" in hint("project.inspect", {"kind": "document"},
                                             code=CapabilityErrorCode.INVALID_ARGUMENTS)
    seen.clear()
    assert not hint("project.inspect", {"kind": "document"}, code=CapabilityErrorCode.PERMISSION_DENIED)
    assert not shell("soffice missing")
