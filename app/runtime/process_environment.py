"""Explicit environment shared by owned Windows subprocesses."""
import os
from pathlib import Path, PureWindowsPath
import re
from tempfile import gettempdir
from time import sleep


SYSTEM = frozenset({"systemroot", "systemdrive", "windir"})
EXECUTION = SYSTEM | {"path", "pathext", "comspec", "temp", "tmp", "programfiles",
                      "programfiles(x86)", "programw6432"}
PROFILE = {"userprofile", "appdata", "localappdata", "homedrive", "homepath"}
WORKER_HOME_PREFIX = "orsi-worker-home-"
SHELL_HOME_PREFIX = "orsi-shell-home-"
_PROFILE_NAME = r"orsi-(?:shell|worker)-home-[a-z0-9_]{8}"
WORKER_HOME_NOTICE = (
    "A disposable worker profile is temporary. Do not use it as a user destination. "
    "If you inferred this path for a requested user folder in full-local scope, correct the location "
    "with filesystem.stat on Desktop, Documents or Downloads. Check existing files before proposing "
    "any new action for approval. Respect explicit paths, workspace limits and denied approvals."
)


def is_worker_home(path):
    """Recognize even a previous call's already-deleted temporary profile."""
    raw = str(path).casefold()
    if WORKER_HOME_PREFIX not in raw and SHELL_HOME_PREFIX not in raw:
        return False
    candidate = PureWindowsPath(raw)
    if not candidate.is_absolute():
        return False
    parts = candidate.parts
    temp = PureWindowsPath(gettempdir().casefold()).parts
    for i, part in enumerate(parts):
        if (re.fullmatch(_PROFILE_NAME, part)
                and (parts[i - 3:i] == ("appdata", "local", "temp") or (i == len(temp) and parts[:i] == temp))):
            return True
    return False


def project_worker_homes(output):
    """Mask the whole temporary prefix even when it contains spaces or braces."""
    if "orsi-" not in output.casefold():
        return output
    separator = r"[\\/]+"
    temp = separator.join(re.escape(part) for part in Path(gettempdir()).as_posix().split("/"))
    return re.sub(temp + separator + _PROFILE_NAME + r"(?![\w-])",
                  "[disposable worker profile]", output, flags=re.IGNORECASE)


def shell_profile_notice(output, home):
    """Label actual worker paths without rewriting shell logs or byte offsets."""
    if Path(home).name.casefold() in output.casefold():
        return {"worker_profile_notice": WORKER_HOME_NOTICE}
    return {}


def process_environment(names=EXECUTION):
    return {key.upper(): value for key, value in os.environ.items() if key.casefold() in names}


def isolated_home(environment, root):
    """Keep dependency caches and implicit credential lookup away from the user's home."""
    root = Path(root)
    environment.update(HOME=str(root), USERPROFILE=str(root), APPDATA=str(root), LOCALAPPDATA=str(root),
                       HOMEDRIVE=root.drive, HOMEPATH=str(root)[len(root.drive):],
                       XDG_CONFIG_HOME=str(root), XDG_CACHE_HOME=str(root), XDG_DATA_HOME=str(root),
                       NETRC=os.devnull)


def cleanup_worker_home(home, *, command_finished=False) -> bool:
    """Return whether the private home was removed. Never repeat the command."""
    # Allow longer locks only after a confirmed exit. Keep the existing
    # shorter wait on interruption and startup failure.
    delays = (0.05, 0.1, 0.2, 0.4)
    if command_finished:
        delays += (0.8, 1.6)
    for delay in (*delays, None):
        try:
            home.cleanup()
            return True
        except OSError as error:
            # Windows can briefly retain a file handle after a child exits.
            if delay is None or getattr(error, "winerror", None) not in {5, 32, 33, 145}:
                if command_finished:
                    return False
                raise
            sleep(delay)
