"""Find the user's Codex program and describe how O.R.S.I. runs it.

Codex only supplies the model. Its own tools, instructions, plugins and history
stay off, so O.R.S.I.'s tools, approvals and audit are the only way to act.
"""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil

from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError

log = logging.getLogger(__name__)
MINIMUM_VERSION = (0, 178, 0)
MISSING = "Codex is not installed on this PC. Install it from OpenAI, then try again."
OUTDATED = "This version of Codex is too old for O.R.S.I. Update Codex, then try again."
_MAX_CATALOG_BYTES = 16 * 1024 * 1024
# Higher than any tool result that O.R.S.I. can send. She bounds and compacts
# her own context, so Codex must not shorten a result behind her back.
_TOOL_OUTPUT_TOKENS = 4_000_000

_FEATURES_OFF = (
    "shell_tool", "unified_exec", "apps", "plugins", "view_image", "image_generation", "multi_agent",
    "multi_agent_v2", "goals", "hooks", "tool_search", "tool_suggest", "skill_mcp_dependency_install",
    "browser_use", "computer_use", "in_app_browser", "code_mode_host", "sleep_tool", "memories",
    "recommended_plugins", "send_async_message", "workspace_dependencies", "personality", "remote_control",
    "standalone_web_search", "default_mode_request_user_input", "agent_message_board",
)
SETTINGS = {
    # A key in the environment or an old login must never turn into metered API use.
    "forced_login_method": "chatgpt",
    "web_search": "disabled",
    "project_doc_max_bytes": 0,
    "notify": [],
    "include_permissions_instructions": False,
    "include_apps_instructions": False,
    "include_environment_context": False,
    "include_collaboration_mode_instructions": False,
    "skills.include_instructions": False,
    "tools.experimental_request_user_input.enabled": False,
    "analytics.enabled": False,
    "history.persistence": "none",
    **{f"features.{name}": False for name in _FEATURES_OFF},
}
_HOME_CONFIG = ("# Written by O.R.S.I. Her sign-in is separate from your own Codex settings.\n"
                'cli_auth_credentials_store = "auto"\n')
_DROPPED_ENVIRONMENT = re.compile(r"(?:OPENAI|CODEX|AZURE_OPENAI)_", re.IGNORECASE)


def _native(path):
    """The real program behind a search result. An npm install only puts a script on the path."""
    if path.suffix.casefold() == ".exe":
        return path
    package = path.parent / "node_modules" / "@openai"
    return next(iter(sorted(package.glob("codex*/**/vendor/*/codex/codex.exe"))), None)


def find_codex(environ=None):
    """Return the installed program. The current folder is never searched."""
    environ = os.environ if environ is None else environ
    folders = [Path(entry.strip('"')) for entry in environ.get("PATH", "").split(os.pathsep) if entry.strip('"')]
    local, roaming = environ.get("LOCALAPPDATA"), environ.get("APPDATA")
    if local:
        folders.append(Path(local) / "Programs" / "OpenAI" / "Codex" / "bin")
    if roaming:
        folders.append(Path(roaming) / "npm")
    for folder in folders:
        if not folder.is_absolute():
            continue
        for name in ("codex.exe", "codex.cmd"):
            candidate = folder / name
            try:
                if candidate.is_file() and (native := _native(candidate)) is not None:
                    return native.resolve(strict=True)
            except OSError:
                continue
    raise CloudInferenceError(MISSING, code=CloudErrorCode.PROVIDER_UNAVAILABLE)


def check_version(user_agent):
    """Older versions lack the switches that keep Codex's own tools off."""
    match = re.search(r"/(\d+)\.(\d+)\.(\d+)", str(user_agent))
    if match is None or tuple(map(int, match.groups())) < MINIMUM_VERSION:
        raise CloudInferenceError(OUTDATED, code=CloudErrorCode.PROVIDER_UNAVAILABLE)


def environment(home, environ=None):
    """Keep the system and proxy settings, without any other OpenAI account or endpoint."""
    values = {key: value for key, value in (os.environ if environ is None else environ).items()
              if not _DROPPED_ENVIRONMENT.match(key)}
    values["CODEX_HOME"] = str(home)
    return values


def home_of(profile_root):
    """Codex needs a real folder, which an encrypted profile does not have. Each profile signs in on its own."""
    from app.settings.paths import PATHS
    owner = str(profile_root or "").casefold()
    return PATHS.state / "subscription" / ("codex-" + sha256(owner.encode("utf-8")).hexdigest()[:16])


def forget_home(profile_root):
    """Remove the sign-in of a deleted profile, also where Codex keeps it outside of its folder."""
    from app.subscription.codex_server import run_codex
    home = home_of(profile_root)
    if not home.is_dir():
        return
    try:
        run_codex([str(find_codex()), "logout"], cwd=home, env=environment(home), timeout=20)
    except Exception as error:
        # Without Codex only its folder can be removed. The sign-in then ends in the ChatGPT account settings.
        log.warning("Codex could not sign out of a deleted profile (%s).", type(error).__name__)
    shutil.rmtree(home)


def prepare_home(home):
    """Codex reads instructions, hooks and server addresses from its home, so O.R.S.I. has one of her own."""
    home = Path(home)
    (home / "workspace").mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    if not config.exists():
        config.write_text(_HOME_CONFIG, encoding="utf-8", newline="\n")
    # What a crash may have left of a recording, a picture or a log. Nothing of a conversation stays here.
    for left in (*home.glob("orsi-speech-*"), home / "generated_images"):
        shutil.rmtree(left, ignore_errors=True)
    for left in home.glob("logs_*.sqlite*"):
        left.unlink(missing_ok=True)
    no_logs(home).write_text("Codex would log conversations here. This file is in the way on purpose.\n", encoding="utf-8")
    return home / "workspace"


def no_logs(home):
    """Codex logs the text of conversations without encryption and has no switch for it. It works without a log folder."""
    return Path(home) / "no-logs"


def overrides(settings):
    """Command line settings win over every file that Codex reads."""
    return [part for key, value in settings.items() for part in ("-c", f"{key}={json.dumps(value)}")]


def direct_catalog(raw):
    """Offer each model with O.R.S.I.'s tools only.

    Codex otherwise wraps the tools of current models in a script runner and
    adds sub-agents, because its model list asks for that.
    """
    if len(raw) > _MAX_CATALOG_BYTES:
        raise ValueError("The Codex model list is too large.")
    catalog = json.loads(raw)
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models or any(
            not isinstance(model, dict) or not isinstance(model.get("slug"), str) for model in models):
        raise ValueError("The Codex model list is invalid.")
    limits = {}
    for model in models:
        window = model.get("context_window")
        if type(window) is int and window > 0:
            limits[model["slug"]] = window
            # Codex would otherwise shorten the conversation before O.R.S.I. does.
            largest = model.get("max_context_window")
            model["context_window"] = max(window, largest if type(largest) is int else 0)
        model.update(tool_mode="direct", multi_agent_version="disabled", experimental_supported_tools=[],
                     shell_type="disabled", apply_patch_tool_type=None, supports_search_tool=False,
                     node_repl_disabled=True, use_responses_lite=False, supports_parallel_tool_calls=True,
                     truncation_policy={"mode": "tokens", "limit": _TOOL_OUTPUT_TOKENS})
    return catalog, limits
