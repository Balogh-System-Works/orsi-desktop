"""Read-only projections for the workstation. No model or credential access."""
import ctypes
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from app.runtime.git_runtime import bundled_git_executable
from app.runtime.process_environment import SYSTEM, process_environment


UNKNOWN = "Unavailable"


class Memory(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("other", ctypes.c_uint64 * 5)]


class HostSampler:
    def __init__(self, root):
        self.root = root
        self.last = None

    def sample(self):
        cpu = ram = disk = UNKNOWN
        if os.name == "nt":
            kernel = ctypes.windll.kernel32
            idle, system, user = (ctypes.c_uint64() for _ in range(3))
            if kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
                total = system.value + user.value
                if self.last and total > self.last[0]:
                    busy = 1 - (idle.value - self.last[1]) / (total - self.last[0])
                    if 0 <= busy <= 1:
                        cpu = f"{busy:.0%}"
                self.last = total, idle.value
            memory = Memory()
            memory.length = ctypes.sizeof(memory)
            if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
                ram = f"{(memory.total - memory.available) / 2**30:.1f} / {memory.total / 2**30:.1f} GiB"
        try:
            space = shutil.disk_usage(self.root)
            disk = f"{space.free / 2**30:.1f} GiB free"
        except OSError:
            pass
        return cpu, ram, disk


def health(views):
    for view in views:
        if view.runtime.revoked:
            return "Stopping"
        if view.startup_error or getattr(view.service, "agent_error", None):
            return "Degraded"
        agent = view.service.agent_runtime
        if agent:
            executor = agent.executor
            state = executor.executor.snapshot
            if state.poisoned or state.shutdown or executor.restart_required:
                return "Restart needed"
            if executor.review_required:
                return "Review needed"
    return "Ready"


def usage(store):
    stats = store.status_snapshot()
    coverage = stats["usage_requests"]
    tokens = (f"{stats['total_tokens']:,} · {coverage}/{stats['model_requests']} requests"
              if coverage and stats["total_tokens"] is not None else UNKNOWN)
    hit = stats["cache_hit_rate"]
    cache = f"{hit:.1f}% · {stats['cache_cached_tokens']:,} tokens" if hit is not None else UNKNOWN
    return tokens, cache


def _read_head(folder):
    def line(path):
        if path.resolve(strict=True) != path:
            raise ValueError
        with path.open("rb") as stream:
            return stream.readline(1024).strip().decode("utf-8")

    value = line(folder / "HEAD")
    if re.fullmatch(r"[a-f0-9]{40}", value):
        return "Detached · " + value[:8], value
    prefix = "ref: refs/heads/"
    branch = value.removeprefix(prefix)
    if (branch == value or not re.fullmatch(r"[\w./-]+", branch)
            or any(part in {"", ".", ".."} for part in branch.split("/"))):
        raise ValueError
    ref = folder / "refs/heads" / branch
    if ref.is_file():
        value = line(ref)
    else:
        packed = folder / "packed-refs"
        if not packed.exists():
            return branch, None
        if packed.resolve(strict=True) != packed or packed.stat().st_size > 2**20:
            raise ValueError
        value = next((row[:40] for row in packed.read_text("utf-8").splitlines()
                      if row[40:] == " refs/heads/" + branch), None)
        if value is None:
            return branch, None
    if not re.fullmatch(r"[a-f0-9]{40}", value):
        raise ValueError
    return branch, value


def git_summary(directory, protected=()):
    """Inspect only an explicitly selected local repository root.

    Never load a workspace's Git config, filters, hooks, credential helpers or
    submodules. Give bundled Git disposable metadata and read the real index
    with optional writes disabled. No parent discovery or network fetches.
    """
    branch = UNKNOWN
    try:
        if (not directory or not directory.is_absolute() or str(directory).startswith("\\\\")
                or os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(directory.anchor) != 3
                or directory.resolve(strict=True) != directory
                or any(directory.is_relative_to(root) for root in protected)):
            return branch, UNKNOWN
        folder = directory / ".git"
        if not folder.exists():
            return "No repository", UNKNOWN
        if not folder.is_dir() or folder.resolve() != folder:
            return branch, UNKNOWN
        branch, head = _read_head(folder)
        git = bundled_git_executable()
        index, objects = folder / "index", folder / "objects"
        if (not git or index.resolve() != index or objects.resolve(strict=True) != objects
                or (objects / "info/alternates").exists() or index.exists() and index.stat().st_size > 16 * 2**20
                or any(root.is_relative_to(directory) for root in protected)):
            return branch, UNKNOWN
        with TemporaryDirectory(prefix="orsi-inspector-") as scratch:
            meta = Path(scratch)
            (meta / "refs").mkdir()
            (meta / "HEAD").write_text(head or "ref: refs/heads/unborn", encoding="ascii")
            env = process_environment(SYSTEM)
            env.update(GIT_INDEX_FILE=str(index), GIT_OBJECT_DIRECTORY=str(objects),
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="",
                       GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
                       GIT_ATTR_NOSYSTEM="1", HOME=scratch)
            result = subprocess.run([str(git), "--git-dir=" + scratch, "--work-tree=" + str(directory),
                "-c", "core.autocrlf=true", "status", "--porcelain=v1", "--no-renames",
                "--ignore-submodules=all", "--untracked-files=normal"], cwd=scratch, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=3, check=True)
        rows = result.stdout.decode("utf-8", "replace").splitlines()
        count = "1 change" if len(rows) == 1 else f"{len(rows)} changes"
        return branch, ("\n".join([count, *rows[:3]]) if rows else "Clean")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return branch, UNKNOWN
