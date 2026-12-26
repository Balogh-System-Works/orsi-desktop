"""The cloud runtime starts offline, without credentials, a local server or a local model."""
from pathlib import Path

import pytest


def test_offline_sdk_runtime_verification_uses_no_real_credentials(monkeypatch):
    from tools.verify_openai_runtime import verify
    monkeypatch.setenv("OPENAI_API_KEY", "never-export-this")
    report = verify(Path.cwd())
    assert report["passed"] and report["sdk_transport_fixture_passed"]
    assert "never-export-this" not in str(report)


@pytest.mark.parametrize("model_present", [False, True])
def test_cloud_tools_start_without_local_server_or_model(tmp_path, monkeypatch, model_present):
    import app.startup as startup
    from app.settings.paths import RuntimePaths
    from app.settings.agent import AgentFeatureConfig
    from app.runtime.skills import SkillRegistry
    from app.settings.openai_cloud import OpenAICloudConfig
    paths = RuntimePaths(tmp_path, tmp_path / "config", tmp_path / "models", tmp_path / "state")
    paths.ensure_directories()
    config = OpenAICloudConfig.model_validate(__import__("json").loads((Path.cwd() / "config/cloud.json").read_text()))
    monkeypatch.setattr(startup, "PATHS", paths)
    monkeypatch.setattr(startup, "load_cloud_config", lambda: config)
    if model_present:
        from types import SimpleNamespace
        model_path = tmp_path / "models/fixture.gguf"
        model_path.touch()
        monkeypatch.setattr(startup, "load_model_config", lambda: SimpleNamespace(resolved_model_path=model_path,
            maximum_context_length=16384, max_tokens=4096,
            select_context=lambda **kwargs: SimpleNamespace(length=16384)))
        monkeypatch.setattr(startup, "LocalModelCatalog", lambda *args: SimpleNamespace(profiles=None, models=[], current_id="fixture.gguf"))
    registry = SkillRegistry(global_root=tmp_path / "skills")
    service, _, error, inference = startup.build_application(
        agent_config_override=AgentFeatureConfig(filesystem_stat_enabled=True, filesystem_read_text_enabled=True),
        skill_registry_override=registry)
    try:
        assert service is not None and error is None
        assert service.automatic_skills_enabled is False
        assert inference.mode == "cloud" and inference.local is None
        assert "filesystem.stat" in service.agent_capabilities and "filesystem.read_text" in service.agent_capabilities
        assert inference.cloud._client is None
    finally:
        service.shutdown()
