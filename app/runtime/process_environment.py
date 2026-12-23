"""Explicit environment shared by owned Windows subprocesses."""
import os
from pathlib import Path
from time import sleep


SYSTEM = frozenset({"systemroot", "systemdrive", "windir"})
EXECUTION = SYSTEM | {"path", "pathext", "comspec", "temp", "tmp", "programfiles",
                      "programfiles(x86)", "programw6432"}
PROFILE = {"userprofile", "appdata", "localappdata", "homedrive", "homepath"}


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
