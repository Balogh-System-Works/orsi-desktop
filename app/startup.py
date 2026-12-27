from __future__ import annotations

import logging
from hashlib import sha256
import socket
from pathlib import Path

from app.agent.bootstrap import build_agent_runtime
from app.conversation import ConversationService, ConversationStore
from app.conversation.store import TurnHistoryError
from app.conversation.startup_diagnostics import history_startup_code, history_startup_message
from app.inference import (
    HybridInferenceEngine,
    InferenceUnavailable,
    LazyInferenceEngine,
    LlamaCppInferenceEngine,
    LlamaServerInferenceEngine,
    OpenAICompatibleInferenceEngine,
    OpenAIResponsesInferenceEngine,
    load_cloud_config,
)
from app.security.host_access import (
    HostAccessPolicy,
)
from app.settings.agent import AgentFeatureConfig, load_agent_feature_config
from app.settings.model import detect_nvidia_memory_mib, load_model_config
from app.settings.local_models import LocalModelCatalog
from app.settings.paths import PATHS
from app.settings.openai_cloud import OpenAICloudConfig
from app.settings.personality import PersonalitySettings
from app.settings.response_language import ResponseLanguageSettings
from app.settings.voice import VoiceSettings
from app.infrastructure.baseline import BaselineRecorder
from app.runtime.skills import SkillRegistry
from app.state.storage import JsonStore


log = logging.getLogger(__name__)


def build_application(
    *,
    agent_config_override: AgentFeatureConfig | None = None,
    full_local_read_acknowledged: bool = False,
    skill_registry_override: SkillRegistry | None = None,
    profile_session=None,
    session_credentials=False,
    thread_of=None,
    thread_id=None,
    temporary=False,
):
    """Build inference, private conversation state, skills and the optional agent.

    Default skill discovery is global-only. An explicit registry override can
    supply a chosen project scope; the application's checkout is not inferred.
    A temporary thread keeps its conversation, attachments and run records in
    memory, and neither uses earlier chats nor adds to them.
    """
    from app.security.confidentiality import restricted_local

    local_restriction = restricted_local()
    state = PATHS.state
    credentials = None
    if session_credentials:
        from app.vault.credentials import SessionCredentialProvider
        credentials = SessionCredentialProvider()
    protected_roots = ()
    if profile_session is not None:
        from app.vault.session import ProfileSession
        from app.vault.credentials import CredentialProvider, SessionCredentialProvider
        from app.vault.logging import configure_profile_logging
        if not isinstance(profile_session, ProfileSession):
            raise TypeError("Select an unlocked personal profile session.")
        profile_session.require_active()
        state = profile_session.storage_path("state")
        if thread_of is not None and thread_of.profile_session is not profile_session:
            raise ValueError("Threads require the original unlocked profile.")
        if profile_session.encrypted and thread_of is None:
            from app.orchestration.store import reclaim_finished_run_slots
            from app.vault.types import VaultError
            try:
                with profile_session.operation() as vault:
                    reclaim_finished_run_slots(vault, state / "runs_v2")
            except (OSError, VaultError) as exc:
                code = history_startup_code(exc, stage="reconcile")
                return None, {"hostname": socket.gethostname() or "Windows PC"}, \
                    history_startup_message(code, error=exc), None
        if thread_of is None:
            configure_profile_logging(profile_session)
        credentials = (CredentialProvider(profile_session) if profile_session.encrypted
                       else SessionCredentialProvider(profile_session))
        protected_roots = (*profile_session.protected_roots, PATHS.state)
        if skill_registry_override is not None:
            from app.vault.skills import VaultSkillRegistry
            if profile_session.encrypted and (not isinstance(skill_registry_override, VaultSkillRegistry) or skill_registry_override.session is not profile_session):
                raise TypeError("Personal skills must belong to the selected profile.")
    if skill_registry_override is not None and not isinstance(skill_registry_override, SkillRegistry):
        raise TypeError("Application skills must use a SkillRegistry.")
    if not isinstance(full_local_read_acknowledged, bool):
        raise TypeError("Full local read acknowledgement must be a boolean.")
    if agent_config_override is not None and not isinstance(
        agent_config_override, AgentFeatureConfig
    ):
        raise TypeError("Agent configuration overrides must be AgentFeatureConfig values.")

    agent_config = agent_config_override
    agent_config_error = None
    if agent_config is None:
        try:
            agent_config = load_agent_feature_config()
        except (OSError, TypeError, ValueError):
            log.exception("The capability-agent configuration is invalid.")
            agent_config_error = _AGENT_STARTUP_ERROR
    if (
        agent_config is not None
        and agent_config.full_local_read_enabled
        and not full_local_read_acknowledged
    ):
        agent_config = agent_config.model_copy(update={"full_local_read_enabled": False})
    if local_restriction and agent_config is not None:
        agent_config = agent_config.model_copy(update=dict(
            web_search_enabled=False, application_launch_enabled=False,
            shell_run_enabled=False, project_verify_enabled=False, project_inspect_enabled=False,
            general_execution_enabled=False, deployment_enabled=False,
            full_local_read_enabled=False, full_local_write_enabled=False,
        ))
    cloud_engine = None
    cloud_config = None
    cloud_error = None
    if not local_restriction:
        try:
            cloud_config = load_cloud_config()
            cloud_engine = (
                OpenAIResponsesInferenceEngine(
                    cloud_config,
                    **({"api_key": ""} if credentials is not None else {}),
                    selection_path=state / "cloud_model_selection_v1.json",
                    rate_limits_path=state / "cloud_rate_limits_v1.json",
                    profile_session=profile_session,
                    model_cache_path=state / "cloud_model_inventory_v1.json" if profile_session is not None else None,
                )
                if isinstance(cloud_config, OpenAICloudConfig)
                else OpenAICompatibleInferenceEngine(cloud_config,
                    **({"api_key": ""} if credentials is not None else {}))
            )
        except Exception:
            log.exception("Cloud inference could not be configured.")
            cloud_error = "Cloud model configuration failed."
    else:
        cloud_error = "Cloud connections are disabled for this Restricted Local launch."
    if (agent_config is not None and agent_config.filesystem_stat_enabled
            and not (PATHS.root / "runtime/llama-server/llama-server.exe").is_file()
            and not (isinstance(cloud_config, OpenAICloudConfig) and cloud_engine is not None)):
        # Preserve the established local/legacy chat-only fallback. Responses
        # tools need no local server and keep their separate capability runtime.
        agent_config = AgentFeatureConfig()
        agent_config_error = _AGENT_STARTUP_ERROR
    subscription_engine = claude_engine = None
    if not local_restriction:
        try:
            subscription_engine = _subscription_engine(state, profile_session, thread_of,
                                                       image_settings=getattr(cloud_engine, "image_settings", None))
        except Exception:
            log.exception("Subscription inference could not be configured.")
        try:
            claude_engine = _claude_engine(state, profile_session, thread_of)
        except Exception:
            log.exception("Claude could not be configured.")
    local_engine = None
    local_error = None
    model_catalog = None
    try:
        model_config = load_model_config()
        model_catalog = LocalModelCatalog(PATHS.models, PATHS.config / "model.json", model_config,
            **({"selection_path": state / "local_model_selection_v1.json"} if profile_session is not None else {}))
        if model_catalog.profiles is not None or any(
            item.id == model_catalog.current_id for item in model_catalog.models
        ):
            model_config = model_catalog.configuration(model_catalog.selected_id())
            model_catalog.current_config = model_config
        if not model_config.resolved_model_path.is_file():
            raise InferenceUnavailable(
                f"No local GGUF model found at {model_config.resolved_model_path}. "
                "Update config/model.json."
            )
        gpu_memory = detect_nvidia_memory_mib()
        context_hint = model_config.select_context(
            native_context=model_config.maximum_context_length,
            gpu_offload_available=gpu_memory is not None,
            gpu_memory_mib=gpu_memory,
            model_size_bytes=model_config.resolved_model_path.stat().st_size,
        )
        backend_factory = (LlamaServerInferenceEngine
                           if getattr(model_config, "vision", None) is not None or (agent_config is not None and agent_config.filesystem_stat_enabled)
                           else LlamaCppInferenceEngine)
        if backend_factory is LlamaServerInferenceEngine and not (
            PATHS.root / "runtime" / "llama-server" / "llama-server.exe"
        ).is_file():
            raise InferenceUnavailable("The pinned local tool-call server is missing.")
        initial_model_id = model_catalog.current_id
        def local_factory():
            # Check current free memory again when the lazy backend actually loads.
            config = (model_catalog.configuration(initial_model_id)
                      if any(item.id == initial_model_id for item in model_catalog.models)
                      else model_config)
            backend = backend_factory(config)
            model_catalog.current_config = config
            return backend
        local_engine = LazyInferenceEngine(
            local_factory,
            context_length=context_hint.length,
            max_response_tokens=model_config.max_tokens,
            supports_local_document_inputs=True,
            supports_local_image_inputs=getattr(model_config, "vision", None) is not None,
        )
    except Exception as exc:
        log.exception("Local inference could not be configured.")
        local_error = (
            str(exc)
            if isinstance(exc, InferenceUnavailable)
            else f"Local model configuration failed: {exc}"
        )

    inference = None
    startup_error = None
    try:
        inference = HybridInferenceEngine(
            local=local_engine,
            cloud=cloud_engine,
            subscription=subscription_engine,
            claude=claude_engine,
            default_mode=cloud_config.default_mode if cloud_config else "local",
            local_error=local_error,
            fallback_to_local=cloud_config.fallback_to_local if cloud_config else False,
            model_catalog=model_catalog if agent_config is not None
                and agent_config.filesystem_stat_enabled else None,
            local_factory=LlamaServerInferenceEngine
                if model_catalog is not None and agent_config is not None
                and agent_config.filesystem_stat_enabled else None,
            **({"credential_provider": credentials,
                "connection_id": "cloud-" + sha256(
                    (cloud_config.base_url + "\0" + cloud_config.api_key_environment).encode()).hexdigest()}
               if credentials is not None and cloud_config is not None else {}),
        )
        if credentials is not None and cloud_config is not None:
            setup = JsonStore(profile_session.storage_path("setup/profile_v1.json")).load({}) if profile_session is not None else {}
            if inference.connection_id not in credentials._policies:
                credentials.configure(inference.connection_id, setup.get("credential_policy", "ask_each_session"))
    except InferenceUnavailable:
        startup_error = " ".join(
            error for error in (local_error, cloud_error) if error
        ) or "No inference backend is available."

    service = memory = temporary_session = None
    if inference is not None:
        try:
            if temporary:
                if thread_of is None or thread_id is not None:
                    raise ValueError("Temporary chats are new threads of an open profile.")
                from app.vault.temporary import TemporarySession, temporary_conversation
                temporary_session = TemporarySession()
                store = temporary_conversation(temporary_session)
            elif thread_of is not None:
                store = thread_of.store.open_thread(thread_id)
            elif profile_session is not None and profile_session.encrypted:
                from app.vault.attachments import VaultAttachmentStore
                attachments = VaultAttachmentStore(state / "conversation_v1" / "attachments")
            else:
                attachments = None
            if thread_of is None:
                store = ConversationStore(state / "conversation_v1" / "conversation.json", attachment_store=attachments,
                    preserve_pending=agent_config is not None)
        except (TurnHistoryError, OSError) as exc:
            code = history_startup_code(exc, stage="load")
            log.error("Durable conversation history could not be opened safely (%s).", code)
            return None, {"hostname": socket.gethostname() or "Windows PC"}, \
                history_startup_message(code, error=exc), inference
        agent_runtime = None
        host_access_policy = None
        agent_error = agent_config_error
        try:
            if agent_config is not None and agent_config.filesystem_stat_enabled:
                if thread_of is not None and thread_of.agent_runtime is None:
                    raise ValueError("The workstation agent is unavailable.")
                host_access_policy = (
                    HostAccessPolicy.full_local(
                        application_root=PATHS.root,
                        user_home=Path.home(),
                        acknowledged=True,
                        use_windows_known_folders=True,
                    )
                    if agent_config.full_local_read_enabled
                    else HostAccessPolicy.portable_root(PATHS.root)
                )
                if protected_roots:
                    from dataclasses import replace
                    host_access_policy = replace(host_access_policy, protected_roots=protected_roots)
                from app.settings.web import WebSearchSettings
                web_settings = None
                if thread_of is not None:
                    web_settings = thread_of.web_settings
                elif agent_config.web_search_enabled:
                    web_settings = WebSearchSettings(JsonStore(state / "web_search_v1.json"))
                from app.portable.workspace import Workspace
                workspace = Workspace(PATHS.root, profile_session)
                deployment = None
                from app.deployment.profiles import DeploymentVault
                if agent_config.deployment_enabled and DeploymentVault.eligible(profile_session, PATHS.root):
                    from app.deployment.service import DeploymentService
                    deployment_vault = DeploymentVault(profile_session, PATHS.root)
                    deployment = DeploymentService(PATHS.root, deployment_vault)
                from app.capabilities.thread_open import ThreadAccess
                agent_runtime = build_agent_runtime(
                    inference,
                    web_settings=web_settings,
                    config=agent_config,
                    portable_root=PATHS.root,
                    state_directory=PATHS.state,
                    host_access_policy=host_access_policy,
                    workspace=workspace,
                    thread_access=ThreadAccess(),
                    **({"workstation_agent": thread_of.agent_runtime} if thread_of is not None else {}),
                    **({"deployment": deployment} if deployment is not None else {}),
                    **({"journal_path": state / "capability_journal_v1.json"} if profile_session is not None else {}),
                    # The journal is shared and only holds digests. Run records hold what was said.
                    **({"run_directory": temporary_session.storage_path("state") / "runs_v2"} if temporary_session else {}),
                )
        except Exception:
            log.exception("The capability agent could not start safely.")
            host_access_policy = None
            agent_error = _AGENT_STARTUP_ERROR
        try:
            if skill_registry_override is not None:
                skill_registry = skill_registry_override
            elif profile_session is not None and profile_session.encrypted:
                from app.vault.skills import VaultSkillRegistry
                skill_registry = VaultSkillRegistry(profile_session)
            elif profile_session is not None:
                skill_registry = SkillRegistry(global_root=profile_session._vault.root / "skills")
            else:
                skill_registry = SkillRegistry()
            if thread_of is None:
                skill_registry.discover()
            if thread_id is not None and store.has_processing_history:
                mode = (store.processing_scope or "local").partition(":")[0]
                if mode != inference.mode and mode in inference.available_modes:
                    # Selecting history must never start a connection or prompt
                    # for credentials. Submission still validates the recipient.
                    inference.restore_thread_mode(mode)
            from app.settings.interactive import InteractiveSettings
            from app.settings.workspace_switch import WorkspaceSwitchSettings
            if temporary_session is not None:
                pass
            elif thread_of is not None:
                memory = thread_of.memory
            else:
                from app.memory import facts
                from app.memory.recall import ConversationMemory
                from app.settings.memory import MemorySettings
                from app.memory.vectors import DIRECTORY
                memory = ConversationMemory(store, MemorySettings(JsonStore(state / "memory_v1.json")),
                                            vectors=state / DIRECTORY, facts=state / facts.DIRECTORY,
                                            forgotten=JsonStore(state / "memory_forgotten_v1.json"),
                                            usage=JsonStore(state / "memory_usage_v1.json"),
                                            saved=JsonStore(state / "memory_saved_v1.json"),
                                            summaries=JsonStore(state / "memory_summary_v1.json"))
            private_files = None
            if thread_of is not None:
                private_files = thread_of.private_files
            elif profile_session is not None:
                from app.vault.private_files import PrivateFiles
                private_files = PrivateFiles(profile_session)
            service = ConversationService(
                inference,
                store,
                automatic_titles=temporary_session is None,
                memory=memory,
                private_files=private_files,
                skill_registry=skill_registry,
                automatic_skills_enabled=False,
                agent_runtime=agent_runtime,
                portable_root=PATHS.root if agent_runtime is not None else None,
                allowed_read_roots=(
                    host_access_policy.permission_roots()
                    if host_access_policy is not None
                    else ()
                ),
                host_access_policy=host_access_policy,
                agent_error=agent_error,
                web_settings=web_settings if agent_runtime is not None else None,
                interactive_settings=InteractiveSettings(JsonStore(state / "interactive_responses_v1.json")),
                workspace_switch_settings=WorkspaceSwitchSettings(
                    JsonStore(state / "workspace_switch_v1.json")
                ),
                voice_settings=VoiceSettings(
                    JsonStore(state / "voice_preferences_v2.json"), session=profile_session,
                    legacy_store=JsonStore(state / "voice_preferences_v1.json")),
                personality_settings=PersonalitySettings(
                    JsonStore(state / "personality_selection_v1.json"), session=profile_session),
                response_language_settings=ResponseLanguageSettings(
                    JsonStore(state / "response_language_v1.json"), session=profile_session),
            )
            service.owns_memory = thread_of is None
            if temporary_session is not None:
                service.temporary, service.profile_memory = temporary_session, thread_of.memory
            service.settle_unrecoverable_task()
            if thread_of is None and service.pending_task is None:
                # Ordinary launches retain the existing fresh-chat behavior.
                service.new_session(preserve_history=True)
        except (TurnHistoryError, OSError) as exc:
            code = history_startup_code(exc, stage="reconcile")
            log.error("Durable conversation outcomes could not be reconciled safely (%s).", code)
            if memory is not None and thread_of is None:
                memory.close()
            if agent_runtime is not None:
                agent_runtime.shutdown()
            return None, {"hostname": socket.gethostname() or "Windows PC"}, \
                history_startup_message(code, error=exc), inference
        if thread_of is None and callable(getattr(inference, "record_baseline", None)):
            effective_flags = agent_config if agent_runtime is not None else AgentFeatureConfig()
            inference.baseline_observer = BaselineRecorder(
                PATHS.root, state / "diagnostics" / "effective_baseline_v1.json",
                effective_flags, agent_available=agent_runtime is not None, local_catalog=model_catalog)
            inference.record_baseline()
        if profile_session is not None:
            service.profile_session = profile_session
            profile_session.open_conversations.add(store)
            if temporary_session is not None:
                profile_session.register(clear=temporary_session.lock)
            if service.owns_memory:
                profile_session.register(stop=memory.stop, drain=memory.drain, clear=memory.close)
            profile_session.register(stop=service.stop_for_profile,
                drain=service.drain_for_profile, clear=service.clear_for_profile)
            if not profile_session.encrypted:
                from app.runtime.skills.contracts import SkillDiscoveryReport
                profile_session.register(clear=store.forget_protected_state)
                profile_session.register(clear=lambda: setattr(skill_registry, "_report", SkillDiscoveryReport()))

        if thread_of is None and service is not None:
            def open_thread(identity=None, *, temporary=False):
                if profile_session is not None:
                    profile_session.require_active()
                    if identity and any(item.session_id == identity for item in profile_session.open_conversations):
                        raise TurnHistoryError("Select the existing thread view.")
                return build_application(agent_config_override=agent_config,
                    full_local_read_acknowledged=full_local_read_acknowledged,
                    skill_registry_override=service.skill_registry, profile_session=profile_session,
                    session_credentials=session_credentials, thread_of=service, thread_id=identity, temporary=temporary)
            service.open_thread = open_thread
        if service is not None:
            service.workstation_thread = True
            service.workstation_child = thread_of is not None
    host = {"hostname": socket.gethostname() or "Windows PC"}
    return service, host, startup_error, inference


def _subscription_engine(state, profile_session, thread_of, *, image_settings):
    """Every thread has its own engine. The Codex program and the sign-in behind them are shared."""
    from app.subscription.codex_account import CodexAccount
    from app.subscription.codex_engine import CodexInferenceEngine
    from app.subscription.codex_install import home_of
    selection = JsonStore(state / "subscription_selection_v1.json")
    if thread_of is not None:
        shared = getattr(thread_of.inference, "subscription", None)
        return CodexInferenceEngine(shared.account, selection=selection, image_settings=image_settings) if shared else None
    home = home_of(profile_session._vault.root if profile_session is not None else None)
    return CodexInferenceEngine(CodexAccount(home), selection=selection, image_settings=image_settings, owns_account=True)


def _claude_engine(state, profile_session, thread_of):
    """Every thread has its own engine. The account behind them is the one that Claude Code is signed in with."""
    from app.subscription.claude_account import ClaudeAccount
    from app.subscription.claude_engine import ClaudeInferenceEngine
    from app.subscription.claude_process import home_of
    selection = JsonStore(state / "claude_selection_v1.json")
    if thread_of is not None:
        shared = getattr(thread_of.inference, "claude", None)
        return ClaudeInferenceEngine(shared.account, selection=selection) if shared else None
    home = home_of(profile_session._vault.root if profile_session is not None else None)
    return ClaudeInferenceEngine(ClaudeAccount(home), selection=selection, owns_account=True)


_AGENT_STARTUP_ERROR = (
    "Agent mode could not start safely. Chat-only mode remains available."
)
