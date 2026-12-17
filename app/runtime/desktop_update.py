"""Manual source maintenance. No network or process work at import time."""
from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Lock

from app.portable.identity import is_deployed_node
from app.runtime.git_runtime import bundled_git_executable
from app.runtime.owned_process import start_owned_process
from app.runtime.process_environment import EXECUTION, PROFILE, isolated_home, process_environment
from app.security.credential_data import credential_path
from app.settings.paths import PATHS
from app.vault.files import ordinary
from app.vault.types import StorageUnavailable


REPOSITORY_ID = 1483823659
REPOSITORY = "Balogh-System-Works/orsi-desktop"
FETCH_URL = f"https://github.com/{REPOSITORY}.git"
# The former name identifies existing installations only. Never fetch from it.
ORIGINS = {prefix + name.lower() for name in (REPOSITORY, "poetaservus/orsi-desktop")
           for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")}
MAX_METADATA = 64 * 1024
IDENTITY_FAILED = "Update blocked. Could not verify the official GitHub repository. Check GitHub access and retry later."
MAIN = "refs/remotes/origin/main"
OID = re.compile("[0-9a-f]{40}")
HELPER = "packaging/update-desktop.ps1"
BUILDER = "packaging/build-portable-runtime.ps1"
REQUIRED = {"ORSI.cmd", BUILDER, HELPER, "app/main.py", "app/runtime/desktop_update.py"}
SOURCE = {"app", "docs", "packaging", "spec", "tests", "tools", ".github"}
DEFAULTS = {"config/" + name + ".json" for name in
            ("agent", "cloud", "model", "pricing", "website-deployment.example")}
COLLISION = "Update blocked. Incoming files overlap local or protected storage. Review the checkout manually."
CHANGED = "Update blocked. The approved revisions changed. Check for updates again."
BUSY = "Update blocked. Another update or setup is running. Wait for it to finish."
REPAIR = "Update check failed. Check folder permissions and run ORSI.cmd to verify the runtime."
UNAVAILABLE = ("Update unavailable for this installation type. ZIP copies and portable nodes cannot "
               "update here. A source clone with its original .git folder is required.")
_checking = Lock()


class UpdateError(Exception):
    """Fixed public messages only. Never display Git stderr, URLs from config or local paths."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _verified_endpoint():
    """Resolve the same public repository afresh before each fetch, including maintenance."""
    try:
        # A direct connection has no redirect, proxy, cookie or credential handlers.
        connection = HTTPSConnection("api.github.com", timeout=10)
        try:
            connection.request("GET", f"/repositories/{REPOSITORY_ID}", headers={
                "User-Agent": "ORSI-Desktop-Updater", "Accept": "application/vnd.github+json",
                "Cache-Control": "no-cache",
            })
            with connection.getresponse() as response:
                if response.status in (403, 429):
                    raise UpdateError("GitHub API access is restricted or rate limited. Try updating later.")
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise UpdateError(IDENTITY_FAILED)
                expected = response.length
                body = response.read(MAX_METADATA + 1)
                if len(body) > MAX_METADATA or (expected is not None and len(body) != expected):
                    raise UpdateError(IDENTITY_FAILED)
        finally:
            connection.close()
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (OSError, HTTPException, ValueError, RecursionError):
        raise UpdateError(IDENTITY_FAILED) from None

    if (not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] != REPOSITORY_ID
            or data.get("private") is not False or data.get("fork") is not False
            or data.get("visibility") != "public" or data.get("default_branch") != "main"):
        raise UpdateError(IDENTITY_FAILED)
    # Never pass a URL supplied by the API or local Git configuration to Git.
    for field, expected in (("full_name", REPOSITORY), ("clone_url", FETCH_URL)):
        value = data.get(field)
        if not isinstance(value, str) or not value.isascii() or value.lower() != expected.lower():
            raise UpdateError(IDENTITY_FAILED)
    return FETCH_URL


@dataclass(frozen=True)
class Revision:
    current: str
    target: str
    count: int = 0
    summaries: tuple[str, ...] = ()


def installed_revision(root):
    """Display a local hint without starting Git, even on an offline or locked desktop."""
    git = root / ".git"
    try:
        ordinary(git / "HEAD")
        with (git / "HEAD").open("rt", encoding="utf-8") as stream:
            value = stream.readline(512).strip()
        if value.startswith("ref: refs/heads/"):
            ref = value[5:]
            if not re.fullmatch(r"refs/heads/[\w./-]+", ref) or ".." in ref:
                return ""
            ordinary(git / ref)
            if (git / ref).is_file():
                with (git / ref).open("rt", encoding="ascii") as stream:
                    value = stream.readline(64).strip()
            else:
                ordinary(git / "packed-refs")
                with (git / "packed-refs").open("rt", encoding="utf-8") as stream:
                    value = next((line[:40] for line in stream if line[40:].strip() == ref), "")
        return value if OID.fullmatch(value) else ""
    except (OSError, ValueError, StorageUnavailable):
        return ""


def _powershell():
    return Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def _plain(path):
    ordinary(path)
    if path.is_file() and path.stat().st_nlink != 1:
        raise UpdateError(COLLISION)


def _locked(lock):
    # PowerShell holds these files with FileShare.None. A crash releases them.
    if lock.is_file():
        try:
            _plain(lock)
            with lock.open("rb"):
                pass
        except (OSError, StorageUnavailable, UpdateError):
            return True
    return False


def maintenance_active(root):
    return _locked(root / ".git/orsi-update.lock")


def _source_path(name):
    parts = name.split("/")
    if (credential_path(name) or re.search(r'[\\:<>"|?*\x00-\x1f]', name)
            or any(not part or part.endswith((" ", ".")) for part in parts)):
        return False
    if len(parts) > 1:
        return parts[0] in SOURCE or name in DEFAULTS
    return (name in {"ORSI.cmd", "ORSI.exe", "Create shortcut.cmd", ".gitignore", ".gitattributes", "LICENSE",
                     "NOTICE", "pyproject.toml"} or bool(re.fullmatch(r"[\w-]+\.md|requirements[-\w]*\.(txt|lock)", name)))


class Checkout:
    def __init__(self, root, protected=(), *, maintenance=False):
        self.root = root
        self.meta = root / ".git"
        if is_deployed_node(root) or not self.meta.is_dir() or not (root / BUILDER).is_file():
            raise UpdateError(UNAVAILABLE)
        for directory in protected:
            path = Path(directory).resolve()
            if root.is_relative_to(path) or (path.is_relative_to(root) and
                    path.relative_to(root).parts[0].casefold() in SOURCE | {"runtime", "config", ".git"}):
                raise UpdateError(COLLISION)
        if not maintenance and (maintenance_active(root) or _locked(root / "runtime/.bootstrap/install.lock")):
            raise UpdateError(BUSY)
        for name in ("config", "HEAD", "index", "objects/pack", "refs/heads/main", MAIN, "packed-refs",
                     "logs/HEAD", "logs/refs/heads/main", "logs/" + MAIN, "ORIG_HEAD", "orsi-update", "orsi-update.lock"):
            _plain(self.meta / name)
        for name in ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply",
                     "rebase-merge", "sequencer", "BISECT_LOG", "info/grafts", "objects/info/alternates",
                     "commondir", "config.worktree"):
            if (self.meta / name).exists():
                raise UpdateError("Update blocked. Finish any Git operation and use a standard full checkout.")
        self.git = bundled_git_executable(root)
        if not self.git:
            raise UpdateError("Update check failed. Bundled Git is missing. Close O.R.S.I. and reopen ORSI.cmd to repair it.")
        for path in (self.git, _powershell(), root / "runtime/python/python.exe",
                     root / "runtime/python/pythonw.exe", *(root / name for name in REQUIRED)):
            if not path.is_file():
                raise UpdateError(REPAIR)
            if path.is_relative_to(root):
                _plain(path)
        for name in ("state", "models", "config", "runtime/.bootstrap/install.lock",
                     "runtime/.bootstrap/install.log", "runtime/llama-server"):
            _plain(root / name)
        self.env = process_environment()
        isolated_home(self.env, self.meta / "HEAD")  # a file, never a home with a .netrc
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                        GCM_INTERACTIVE="never", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
                        GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="https")
        # Reject includes, transport overrides, filters and custom commands *before* status/fetch.
        keys = self.run("config", "--file", ".git/config", "--no-includes", "--name-only", "-z", "--list")
        for key in keys.rstrip("\0").split("\0"):
            if not re.fullmatch(r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|symlinks|"
                                r"ignorecase|autocrlf|longpaths|eol|precomposeunicode|safecrlf)|"
                                r"remote\.[\w.-]+\.(url|fetch|pushurl)|branch\..+\.(remote|merge|"
                                r"vscode-merge-base|rebase)|user\.(name|email|signingkey)|gui\..+", key):
                raise UpdateError("Update blocked. Review custom Git configuration. Use standard clone settings.")
        if (Path(self.run("rev-parse", "--show-toplevel")) != root or
                Path(self.run("rev-parse", "--absolute-git-dir")) != self.meta):
            raise UpdateError(UNAVAILABLE)
        # NUL delimiters keep multiple values and embedded newlines unambiguous.
        urls = self.run("config", "--local", "-z", "--get-all", "remote.origin.url", optional=True)
        origin = urls.removesuffix("\0").removesuffix("/")
        if not origin.isascii() or origin.lower().removesuffix(".git") not in ORIGINS:
            raise UpdateError("Update blocked. Verify that origin points to the official O.R.S.I. repository.")
        if self.run("symbolic-ref", "-q", MAIN, optional=True):
            raise UpdateError("Update blocked. Review the redirected origin/main tracking reference.")

    def run(self, *args, optional=False, config=()):
        command = [str(self.git), "-c", "core.hooksPath=NUL", "-c", "core.fsmonitor=false",
                   "-c", "credential.helper=", "-c", "core.askPass=", "-c", "http.followRedirects=false",
                   "-c", "http.sslBackend=schannel", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                   "-c", "fetch.fsckObjects=true", *config, *args]
        with tempfile.TemporaryFile() as output:
            process = start_owned_process(command, cwd=self.root, env=self.env, stdout=output.fileno())
            try:
                status = process.wait(90 if args[0] == "fetch" else 30)
            except subprocess.TimeoutExpired:
                raise UpdateError("Update check failed. Git timed out. Check connectivity and retry.") from None
            finally:
                process.close()
            if status and not (optional and status == 1):
                if args[0] == "fetch":
                    raise UpdateError("Update check failed. Check GitHub access, disk space and Git permissions, then retry.")
                if args[0] == "merge":
                    raise UpdateError("Update stopped. Close programs using this folder and inspect Git status before retrying.")
                raise UpdateError("Update blocked. Check Git metadata, folder permissions and any unfinished Git operations.")
            output.seek(0)
            data = output.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise UpdateError("Update blocked. Review the unusually large checkout manually.")
            return data.decode("utf-8").rstrip("\r\n")

    def revision(self, ref):
        value = self.run("rev-parse", "--verify", ref + "^{commit}")
        if not OID.fullmatch(value):
            raise UpdateError(CHANGED)
        return value

    def clean_head(self):
        if self.run("symbolic-ref", "-q", "HEAD", optional=True) != "refs/heads/main":
            raise UpdateError("Update blocked. Use the main branch and check again.")
        head = self.revision("HEAD")
        # Never ask Git to compare tracked profile contents or descend into a submodule.
        for entry in filter(None, self.run("ls-files", "-v", "--stage", "-z").split("\0")):
            metadata, name = entry.split("\t", 1)
            if not metadata.startswith(("H 100644 ", "H 100755 ")):
                raise UpdateError("Update blocked. Review hidden index flags, links and submodules.")
            if name not in {"state/.gitkeep", "models/.gitkeep"} and not _source_path(name):
                raise UpdateError(COLLISION)
        if self.run("status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=none"):
            raise UpdateError("Update blocked. Review local changes and untracked files. Retry with a clean checkout.")
        return head

    def fetch(self):
        # Even SSH clones use the public, noninteractive HTTPS endpoint.
        # Limit negotiation to the public tracking history, excluding private local branches.
        known = self.run("rev-parse", "--verify", "--quiet", MAIN, optional=True)
        tips = ["--negotiation-tip=" + known] if OID.fullmatch(known) else []
        self.run("fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                 "--no-auto-maintenance", *tips, _verified_endpoint(), "+refs/heads/main:" + MAIN,
                 config=() if tips else ("-c", "fetch.negotiationAlgorithm=noop"))
        return self.revision(MAIN)

    def validate_paths(self, current, target):
        entries = self.run("ls-tree", "-r", "-z", target).split("\0")
        names = set()
        for entry in filter(None, entries):
            mode, name = entry.split("\t", 1)
            if not mode.startswith(("100644 blob ", "100755 blob ")) or name.casefold() in names:
                raise UpdateError(COLLISION)
            names.add(name.casefold())
        if not {name.casefold() for name in REQUIRED} <= names:
            raise UpdateError("Update blocked. The target lacks required startup or verification files.")
        changes = self.run("diff", "--no-ext-diff", "--no-renames", "--name-status", "-z", current, target, "--")
        fields = iter(changes.removesuffix("\0").split("\0")) if changes else iter(())
        for kind in fields:
            name = next(fields)
            if kind not in {"A", "M", "D"} or not _source_path(name):
                raise UpdateError(COLLISION)
            path = self.root / name
            _plain(path)
            if kind == "A" and path.exists():
                raise UpdateError(COLLISION)

    def inspect(self, approved=None, *, refresh=True):
        current = self.clean_head()
        if approved and (current != approved.current or self.revision(MAIN) != approved.target):
            raise UpdateError(CHANGED)
        target = self.fetch() if refresh else self.revision(MAIN)
        if approved and (target != approved.target or current == target):
            raise UpdateError(CHANGED)
        if current == target:
            if self.clean_head() != current:
                raise UpdateError(CHANGED)
            return Revision(current, target)
        ahead, behind = map(int, self.run("rev-list", "--left-right", "--count", current + "..." + target).split())
        if ahead or not behind:
            reason = "History has diverged" if behind else "Local commits are ahead of GitHub"
            raise UpdateError(f"Update blocked. {reason}. Review local history manually.")
        self.validate_paths(current, target)
        if self.clean_head() != current or self.revision(MAIN) != target:
            raise UpdateError(CHANGED)
        if approved:
            return approved
        lines = self.run("log", "-8", "--format=%s", current + ".." + target).splitlines()
        summaries = tuple("".join(c for c in line if c.isprintable())[:110] for line in lines)
        return Revision(current, target, behind, summaries)


def check(root, protected=(), approved=None):
    """Refresh only on a manual check. Confirmation rechecks the local snapshot."""
    if not _checking.acquire(blocking=False):
        raise UpdateError(BUSY)
    try:
        checkout = Checkout(root, protected)
        result = checkout.inspect(approved, refresh=approved is None)
        if approved:
            record = checkout.meta / "orsi-update"
            temp = tempfile.NamedTemporaryFile(dir=checkout.meta, delete=False)
            try:
                with temp:
                    temp.write(f"{result.current} {result.target} approved\n".encode("ascii"))
                os.replace(temp.name, record)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return result
    except (OSError, StorageUnavailable, ValueError, RuntimeError):
        raise UpdateError(REPAIR) from None
    finally:
        _checking.release()


def launch_maintenance(root, approved):
    """Only called by main after successful Qt, profile and instance shutdown."""
    env = process_environment(EXECUTION | PROFILE | {"orsi_restricted_local", "processor_architecture",
                                                     "processor_architew6432", "programdata", "public"})
    subprocess.Popen([str(_powershell()), "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                      "-File", str(root / HELPER), str(os.getpid()), approved.current, approved.target],
                     cwd=root, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)


def maintain(root, action, previous, target):
    """Short-lived child. Exit before bootstrap can replace this interpreter or Git."""
    checkout = Checkout(root, maintenance=True)
    expected = "closed" if action == "apply" else "updated"
    record = checkout.meta / "orsi-update"
    if not maintenance_active(root) or record.read_text("ascii").strip() != f"{previous} {target} {expected}":
        raise UpdateError(CHANGED)
    if action == "apply":
        checkout.inspect(Revision(previous, target))
        checkout.run("merge", "--ff-only", "--no-edit", "--no-autostash", "--no-overwrite-ignore", target)
    elif action != "verify":
        raise UpdateError(CHANGED)
    if checkout.clean_head() != target:
        raise UpdateError(CHANGED)


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.ERROR)
    try:
        maintain(PATHS.root, *sys.argv[1:])
    except UpdateError as error:
        print(error)
        sys.exit(1)
    except Exception:
        print(REPAIR)
        sys.exit(1)
