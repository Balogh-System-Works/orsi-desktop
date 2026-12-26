"""Explicitly approved, bounded project commands and isolated UI inspection."""
from __future__ import annotations

import base64
import hashlib
from io import BytesIO
import json
import os
import re
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic, sleep
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.capabilities.contracts import (Capability, CapabilityErrorCode as Code,
    CapabilityExecutionError as Error, ExecutionIsolation, FailureStage, PermissionClass)
from app.runtime.browser_runtime import (BROWSER_BUNDLE, BROWSER_REGISTRY, HEADLESS_SHELL,
                                         browser_executable, browser_revisions)
from app.runtime.git_runtime import bundled_git_executable
from app.runtime.document_inspection import executable_identity, file_revision
from app.runtime.office_preview import engine_path, local_engine, short_scratch_parent
from app.runtime.owned_process import start_owned_process
from app.runtime.process_environment import WORKER_HOME_PREFIX, cleanup_worker_home, isolated_home, shell_profile_notice
from app.security.path_policy import resolve_read_path

MAX_INSPECTION_IMAGES = 5  # Four explicit checkpoints and the final viewport.
MAX_INSPECTION_IMAGE_BYTES = 8 * 1024 * 1024
MAX_INSPECTION_WIRE_BYTES = MAX_INSPECTION_IMAGE_BYTES * 4 // 3 + 256 * 1024
_APPLICATION_ROOT = Path(__file__).resolve().parents[2]
# One workstation process can host several capability instances and sessions.
_OFFICE_SLOTS = BoundedSemaphore(6)
# Portable installations keep two interpreters. Plain python is for projects and
# has pytest. app_python runs the application and has the document libraries.
_DOCUMENT_MODULES = frozenset({"openpyxl", "docx", "pptx", "pypdf", "reportlab"})
_MISSING_MODULE = re.compile(r"^ModuleNotFoundError: No module named '(\w+)", re.MULTILINE)


def _bundled_python(*, desktop=False) -> Path | None:
    runtime = _APPLICATION_ROOT / "runtime"
    choices = (runtime / "python",) if desktop else (runtime / "development-tools/python", runtime / "python")
    return next((directory / "python.exe" for directory in choices if (directory / "python.exe").is_file()), None)


def inspection_browser_directory(state_directory, application_root=None):
    root = Path(application_root) if application_root is not None else _APPLICATION_ROOT
    python = root / "runtime/python"
    legacy = (root / "runtime/playwright", root / "state/playwright")
    registry = python / BROWSER_REGISTRY
    if not registry.is_file():
        # Older installations may keep a cache in filesystem-backed state.
        if isinstance(state_directory, (str, os.PathLike)):
            legacy = (Path(state_directory) / "playwright", *legacy)
        return next((directory.resolve() for directory in legacy if directory.is_dir()), None)
    try:
        revision = browser_revisions(registry)[HEADLESS_SHELL]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # The packaged revision is application-owned. Encrypted profile state has no native path.
    return next((directory.resolve() for directory in (python / BROWSER_BUNDLE, *legacy)
                 if browser_executable(directory, HEADLESS_SHELL, revision).is_file()), None)


class ProjectVerificationArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_path: str = Field(min_length=1, max_length=32767)
    kind: Literal["build", "test"]
    executable: str = Field(min_length=1, max_length=32767,
        description="Use an exact absolute executable, a managed alias (python for project code and pytest, app_python for scripts that import "
        "openpyxl, docx, pptx, pypdf or reportlab), or npm/npm.cmd. Put run/build/test in arguments, not executable. No shell command strings.")
    arguments: list[str] = Field(default_factory=list, max_length=64)
    timeout_seconds: int = Field(default=60, ge=1, le=120)

    @model_validator(mode="after")
    def bounded_arguments(self):
        if any(len(value) > 4096 or "\0" in value for value in self.arguments) or sum(map(len, self.arguments)) > 16000:
            raise ValueError("Command arguments exceed their bounds.")
        return self


class InspectionStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["click", "fill", "select_option", "scroll", "visible", "text", "wait", "in_view", "model_loaded",
        "checkpoint", "key", "touch", "scroll_to", "frame_timing", "wheel"] = Field(
        description="select_option selects one native HTML select option by exact value and verifies its current selected value; use a separate text/checkpoint assertion for the resulting app behavior. fill supports text inputs, not native selects. checkpoint records scroll position, target bounds and selected styles without moving the target, plus pixels only when capture_screenshots is true. Use named initial/partial/completed/return checkpoints in one session. key and touch use native input; scroll_to sets an absolute scroll position. frame_timing samples bounded animation-frame intervals, not proof of smooth rendering. in_view only moves offscreen targets.")
    target: str = Field(default="", max_length=256, description="Browser CSS selector or unique desktop automation ID/exact accessible name. Empty scroll target means the page.")
    value: str = Field(default="", max_length=1000,
        description="fill/text/key content, or the exact native option value for select_option (explicitly supply even an empty value).")
    amount: int = Field(default=500, ge=-10000, le=10000)
    state: Literal["visible", "hidden", "attached", "detached"] = "visible"
    timeout_ms: int = Field(default=2000, ge=1, le=15000,
        description="Bounded browser readiness wait. For wait with an empty target, wait this duration. Use wait/hidden for an intro, then in_view for the affected section.")
    label: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_.-]*$",
        description="Unique checkpoint name, such as initial, partial, complete or return.")
    properties: list[str] = Field(default_factory=lambda: ["opacity", "transform", "visibility"], max_length=8,
        description="Checkpoint/frame timing styles: opacity, transform, visibility, display, position, or CSS custom properties such as --words-progress.")
    reference: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_.-]*$",
        description="Earlier checkpoint label for state, scroll or pixel comparisons. Pixel checks compare the same visible target box.")
    expectation: Literal["observe", "visible", "same_state", "scroll_up", "scroll_down",
                         "pixels_changed", "pixels_same"] = "observe"

    @model_validator(mode="after")
    def validate_observation(self):
        if any(value not in {"opacity", "transform", "visibility", "display", "position"}
                and re.fullmatch(r"--[A-Za-z0-9_-]{1,60}", value) is None for value in self.properties):
            raise ValueError("Only selected computed properties and bounded CSS custom properties are supported.")
        if self.action == "checkpoint" and (not self.target or not self.label):
            raise ValueError("A checkpoint requires a selector and unique label.")
        if self.action == "select_option" and (not self.target.strip() or "value" not in self.model_fields_set):
            raise ValueError("select_option requires an exact selector and explicit option value.")
        if self.action != "checkpoint" and (self.label or self.reference or self.expectation != "observe"):
            raise ValueError("Checkpoint assertions require a checkpoint action.")
        if self.expectation in {"same_state", "scroll_up", "scroll_down", "pixels_changed", "pixels_same"} and not self.reference:
            raise ValueError("Comparison assertions require an earlier checkpoint reference.")
        if self.action == "key" and self.value not in {"ArrowDown", "ArrowUp", "PageDown", "PageUp", "Home", "End", "Space"}:
            raise ValueError("Use a supported navigation key.")
        if self.action == "frame_timing" and self.timeout_ms > 2000:
            raise ValueError("Frame timing is bounded to 2000 milliseconds.")
        return self


class ProjectInspectionArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_path: str = Field(min_length=1, max_length=32767,
        description="Project directory, or for kind=document the exact PDF, DOCX, PPTX or XLSX file.")
    kind: Literal["browser", "desktop", "document"]
    pages: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=5,
        description="Document only. Distinct one-based pages or slides, default [1]. Repeat in small batches. "
        "PDF uses bundled Qt PDF. Office uses isolated LibreOffice when available. "
        "Use timeout_seconds=60 for concurrent Office inspections. XLSX uses recalculated Calc print pages. "
        "Inspect each requested page, report partial or unavailable review and repeat after edits.")
    capture_screenshots: bool = Field(default=True, description=(
        "Set false for automated browser checks only or when screenshots are prohibited. "
        "This skips all checkpoint and final screenshots while keeping checks and structural layout diagnostics. "
        "Defaults to true. Desktop inspection requires true."))
    url: str | None = Field(default=None, max_length=2048,
        description="Browser only: required unauthenticated HTTP URL on localhost, 127.0.0.1 or ::1. Use null for desktop.")
    pid: int | None = Field(default=None, ge=1,
        description="Desktop only: existing project process ID. Must be null for browser inspection.")
    steps: list[InspectionStep] = Field(default_factory=list, max_length=12)
    width: int = Field(default=1280, ge=320, le=1920)
    height: int = Field(default=800, ge=240, le=1080)
    timeout_seconds: int = Field(default=30, ge=1, le=60)
    server_executable: str | None = Field(default=None, max_length=32767,
        description="Absolute canonical .exe path for a temporary preview server; Use the managed 'python' alias or an exact executable path. The installed npm/npm.cmd alias is supported. Do not pass shell command strings. Put executable arguments in server_arguments; owned children stop after inspection.")
    server_arguments: list[str] = Field(default_factory=list, max_length=64,
        description="Separate argument strings, excluding the executable. A static Python preview uses ['-m','http.server',PORT,'--bind','127.0.0.1']; match PORT to url. For npm use the project's documented preview script arguments.")

    @model_validator(mode="after")
    def validate_target(self):
        if self.kind == "document":
            if (not self.capture_screenshots or self.steps or self.pid is not None or self.url is not None
                    or self.server_executable is not None or self.server_arguments or len(set(self.pages)) != len(self.pages)):
                raise ValueError("Documents require distinct pages, screenshots and no browser or desktop options.")
            return self
        if self.pages:
            raise ValueError("Page selection requires kind=document.")
        if self.kind == "browser":
            if self.url is None or self.pid is not None:
                raise ValueError("Browser inspection requires a loopback HTTP URL and no PID.")
            local_origin(self.url)
        elif not self.capture_screenshots:
            raise ValueError("Desktop inspection requires capture_screenshots=true.")
        elif self.pid is None or self.url is not None or self.server_executable is not None:
            raise ValueError("Desktop inspection requires an existing project process PID and no URL/server.")
        if self.kind == "desktop" and any(step.action in {"wait", "in_view", "model_loaded"} for step in self.steps):
            raise ValueError("Readiness and viewport actions are browser-only.")
        if self.kind == "desktop" and any(step.action in {"checkpoint", "key", "touch", "scroll_to", "frame_timing"} for step in self.steps):
            raise ValueError("Checkpoint and navigation actions are browser-only.")
        if self.kind == "desktop" and any(step.action == "select_option" for step in self.steps):
            raise ValueError("Native option selection is browser-only.")
        labels = set()
        for step in self.steps:
            if step.action == "wheel" and (self.kind != "browser" or not step.target.strip() or not step.amount):
                raise ValueError("Wheel requires a browser target and nonzero amount.")
            if step.expectation.startswith("pixels_") and not self.capture_screenshots:
                raise ValueError("Pixel comparisons require screenshots.")
            if step.action == "checkpoint":
                if step.label in labels or step.reference and step.reference not in labels:
                    raise ValueError("Checkpoint labels must be unique and references must name an earlier checkpoint.")
                labels.add(step.label)
        if len(labels) >= MAX_INSPECTION_IMAGES:
            raise ValueError("Inspection supports at most four checkpoints.")
        if sum(step.action == "frame_timing" for step in self.steps) > 1:
            raise ValueError("Inspection supports one bounded frame timing capture.")
        if any(step.action in {"in_view", "model_loaded"} and not step.target for step in self.steps):
            raise ValueError("Viewport and model checks require an exact selector.")
        if self.server_arguments and self.server_executable is None:
            raise ValueError("Server arguments require a server executable.")
        if any(len(value) > 4096 or "\0" in value for value in self.server_arguments) or sum(map(len, self.server_arguments)) > 16000:
            raise ValueError("Server arguments exceed their bounds.")
        return self


def local_origin(url: str) -> tuple[str, str, int]:
    value = urlsplit(url)
    if value.scheme != "http" or value.hostname not in {"127.0.0.1", "localhost", "::1"} or value.username or value.password:
        raise ValueError("Only unauthenticated local loopback HTTP previews are supported.")
    return value.scheme, value.hostname, value.port or 80


def inspection_argument_error(details) -> str:
    """Expose schema constraints without echoing submitted values or unknown keys."""
    fields = set(ProjectInspectionArguments.model_fields) | set(InspectionStep.model_fields)
    rules = {
        "missing": "required field is missing",
        "extra_forbidden": "unexpected field; use the advertised schema",
        "literal_error": "use one of the advertised choices",
        "int_type": "must be an integer",
        "bool_type": "must be true or false",
        "string_type": "must be text",
        "list_type": "must be a list",
        "model_type": "must be an object",
    }
    cross_field = {
        "Documents require distinct pages, screenshots and no browser or desktop options.",
        "Page selection requires kind=document.",
        "Wheel requires a browser target and nonzero amount.",
        "Pixel comparisons require screenshots.",
        "Only selected computed properties and bounded CSS custom properties are supported.",
        "A checkpoint requires a selector and unique label.",
        "select_option requires an exact selector and explicit option value.",
        "Checkpoint assertions require a checkpoint action.",
        "Comparison assertions require an earlier checkpoint reference.",
        "Use a supported navigation key.",
        "Frame timing is bounded to 2000 milliseconds.",
        "Checkpoint and navigation actions are browser-only.",
        "Native option selection is browser-only.",
        "Checkpoint labels must be unique and references must name an earlier checkpoint.",
        "Inspection supports at most four checkpoints.",
        "Desktop inspection requires capture_screenshots=true.",
        "Inspection supports one bounded frame timing capture.",
        "Browser inspection requires a loopback HTTP URL and no PID.",
        "Only unauthenticated local loopback HTTP previews are supported.",
        "Desktop inspection requires an existing project process PID and no URL/server.",
        "Readiness and viewport actions are browser-only.",
        "Viewport and model checks require an exact selector.",
        "Server arguments require a server executable.",
        "Server arguments exceed their bounds.",
    }
    hints = []
    for detail in details[:3]:
        location = detail.get("location", [])
        label = ".".join(part if part in fields or part.isdecimal() and len(part) <= 5
            else "field" for part in location) or "arguments"
        message = detail.get("message", "")
        reason = rules.get(detail.get("type"), "does not match the advertised schema")
        if (re.fullmatch(r"Input should be (?:greater|less) than(?: or equal to)? -?[0-9]+", message)
                or re.fullmatch(r"String should have (?:at most|at least) [0-9]+ characters", message)
                or re.fullmatch(r"List should have at most [0-9]+ items after validation, not [0-9]+", message)):
            reason = message
        elif message.removeprefix("Value error, ") in cross_field:
            reason = message.removeprefix("Value error, ")
        hints.append(f"{label}: {reason}")
    return ("Invalid inspection arguments. " + "; ".join(hints))[:500]


def _office_engine(path):
    suffix = path.suffix.lower()
    if suffix not in {".docx", ".pptx", ".xlsx"}:
        return None
    engine = local_engine(_APPLICATION_ROOT)
    # Only the pinned version has been tested with the Calc load settings.
    if engine or suffix == ".xlsx":
        return engine
    # Preserve the existing installed fallback. Never search the project or PATH.
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(key):
            candidate = Path(os.environ[key]) / "LibreOffice/program/soffice.com"
            if candidate.is_file() and candidate.resolve() == candidate:
                return candidate
    return None


def _revision_stamp(revision):
    return hashlib.sha256(json.dumps(revision).encode()).hexdigest()


def document_still_current(output, policy, portable_root, allowed_roots):
    """Revalidate only metadata of the exact approved file under current policy."""
    path = output["project_path"]
    try:
        resolved = (policy.resolve_read(path) if policy is not None else
                    resolve_read_path(path, portable_root=portable_root, allowed_roots=allowed_roots)).resolved
        return (str(resolved) == path and
                _revision_stamp(file_revision(resolved.stat())) == output.get("document_stamp"))
    except (Error, OSError, ValueError):
        return False


def _document_target(path):
    engine = _office_engine(path)
    return {"document_revision": file_revision(path.stat()),
            "office_engine": str(engine) if engine else None,
            "engine_identity": _file_identity(engine) if engine else None}


def _file_identity(path: Path) -> tuple:
    try:
        return executable_identity(path)
    except OSError as exc:
        raise Error(Code.INACCESSIBLE, "The approved executable is no longer accessible.") from exc


def _executable(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute() or path.suffix.lower() != ".exe" or path.name.lower() in {
            "cmd.exe", "powershell.exe", "pwsh.exe", "wscript.exe", "cscript.exe", "mshta.exe"}:
        raise Error(Code.INVALID_ARGUMENTS, "Use an exact absolute executable, without a command shell or batch wrapper. "
            "For npm, pass executable='npm' with arguments=['run','build'] (or server_executable='npm' and server_arguments for inspection). "
            "Other shell commands belong in shell.run, with workdir and command, when advertised.")
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise Error(Code.NOT_FOUND, "The verification executable does not exist. Select its actual installed path. "
            "For npm scripts use executable='npm' with separate arguments, rather than inventing npm.exe.") from exc
    except (OSError, RuntimeError) as exc:
        raise Error(Code.INACCESSIBLE, "The verification executable could not be resolved safely.") from exc
    if not resolved.is_file() or resolved != path or path.is_symlink():
        raise Error(Code.INVALID_ARGUMENTS, "The executable must be a regular file at its canonical path.")
    return resolved


def project_command(raw: str, arguments: list[str]) -> tuple[list[str], tuple[Path, ...]]:
    """Resolve approved executable aliases and bind the actual binary to approval."""
    if raw.casefold() in {"python", "python.exe"}:
        raw = str(_bundled_python() or Path(sys.executable).with_name("python.exe"))
    elif raw.casefold() == "app_python":
        python = _bundled_python(desktop=True)
        if python is None:
            raise Error(Code.NOT_FOUND, "The application Python is not installed here. Use executable='python' or an exact path.")
        raw = str(python)
    path = Path(raw)
    if path.name.lower() not in {"npm", "npm.cmd", "npm.exe"}:
        executable = _executable(raw)
        return [str(executable), *arguments], (executable,)
    if path.is_absolute() and path.suffix.lower() == ".exe":
        executable = _executable(raw)
        return [str(executable), *arguments], (executable,)
    if not path.is_absolute():
        if raw.lower() not in {"npm", "npm.cmd", "npm.exe"}:
            _executable(raw)  # Reject relative paths rather than guessing an installation.
        installed = shutil.which("npm.cmd")
        if installed is None:
            raise Error(Code.NOT_FOUND, "Installed npm.cmd was not found on PATH. Use the actual installed npm.cmd path, "
                "or an approved shell.run command; do not invent npm.exe or repeat the same unavailable command.")
        path = Path(installed)
    try:
        wrapper = path.resolve(strict=True)
        if not wrapper.is_file() or path.is_symlink():
            raise Error(Code.INVALID_ARGUMENTS, "The npm launcher must be a regular installed file.")
        cli = (wrapper.parent / "node_modules" / "npm" / "bin" / "npm-cli.js").resolve(strict=True)
        if not cli.is_file():
            raise FileNotFoundError
        node = wrapper.with_name("node.exe")
        if not node.is_file():
            installed_node = shutil.which("node.exe")
            if installed_node is None:
                raise FileNotFoundError
            node = Path(installed_node)
        executable = _executable(str(node.resolve(strict=True)))
    except FileNotFoundError:
        raise Error(Code.NOT_FOUND, "The npm launcher lacks its Node/npm-cli.js installation. "
            "Use the actual installed npm.cmd path or shell.run with the documented package command. "
            "Do not repeat this launcher or guess a nonexistent npm.exe.") from None
    except Error:
        raise
    except (OSError, RuntimeError):
        raise Error(Code.INACCESSIBLE, "The installed npm command could not be resolved safely.") from None
    return [str(executable), str(cli), *arguments], (wrapper, executable, cli)


def _missing_library_hint(arguments, result) -> dict:
    """Point the model to the interpreter that has the library. The check stays failed."""
    if (result["exit_code"] in {0, None} or arguments.executable.casefold() not in {"python", "python.exe"}
            or _bundled_python() == _bundled_python(desktop=True)):
        return {}
    if not _DOCUMENT_MODULES.intersection(_MISSING_MODULE.findall(result["output"])):
        return {}
    return {"hint": "This python has no document libraries. If the script does not need pytest, repeat the check "
                    "with executable='app_python' to record its result."}


def worker_environment() -> dict[str, str]:
    # Do not inherit provider keys or arbitrary project hooks from the host environment.
    from app.runtime.process_environment import process_environment
    values = process_environment()
    # Windows PowerShell cannot resolve LocalAppData in an isolated home. It would
    # write its module cache into the project folder. NUL turns that cache off.
    values.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PSMODULEANALYSISCACHEPATH="NUL")
    python = _bundled_python()
    git = bundled_git_executable()
    directories = [str(executable.parent) for executable in (python, git) if executable is not None]
    if directories:
        managed = {os.path.normcase(directory) for directory in directories}
        inherited = values.get("PATH", "").split(os.pathsep)
        values["PATH"] = os.pathsep.join(directories + [entry for entry in inherited
            if entry and os.path.normcase(entry) not in managed])
    if git is not None:
        # MinGit's vendor config includes any installed Git configuration and
        # enables its credential manager. Owned workers already isolate HOME.
        values["GIT_CONFIG_NOSYSTEM"] = "1"
    return values


def run_worker(command: list[str], *, cwd: Path, timeout: float, cancellation, limit=48 * 1024, windows_command_line=None,
               job_memory_bytes=1024 * 1024 * 1024, environment=None, report_worker_home=False) -> dict:
    """Drain capped pipe output; atomically own and release all worker descendants."""
    read_fd, write_fd = os.pipe()
    data, exceeded, finished = bytearray(), Event(), Event()
    process = None
    temporary_home = None
    home_removed = True
    exit_code = None
    def drain():
        with os.fdopen(read_fd, "rb", buffering=0) as stream:
            while chunk := stream.read(4096):
                room = max(0, limit - len(data))
                data.extend(chunk[:room])
                if len(chunk) > room:
                    exceeded.set()
        finished.set()
    reader = Thread(target=drain, daemon=True)
    reader.start()
    reason = None
    try:
        cancellation.raise_if_cancelled()
        env = worker_environment()
        if environment is not None:
            env.update(environment)
        temporary_home = TemporaryDirectory(prefix=WORKER_HOME_PREFIX)
        isolated_home(env, temporary_home.name)
        process = start_owned_process(command, cwd=cwd, env=env, stdout=write_fd, stderr=write_fd,
            windows_command_line=windows_command_line, job_memory_bytes=job_memory_bytes)
        os.close(write_fd)
        write_fd = None
        deadline = monotonic() + timeout
        while True:
            cancellation.raise_if_cancelled()
            if exceeded.is_set():
                reason = "output_limit"
                break
            if monotonic() >= deadline:
                reason = "timeout"
                break
            if process.poll() is not None:
                break
            sleep(0.01)
        exit_code = process.poll()
    finally:
        try:
            if process is not None:
                process.close()  # Includes descendants even after the parent has exited.
        except OSError as exc:
            raise Error(Code.OUTCOME_UNKNOWN, "Worker shutdown could not be confirmed. Review the operation before retrying.",
                        stage=FailureStage.PROCESS_RELEASE) from exc
        finally:
            if write_fd is not None:
                os.close(write_fd)
            reader.join(5)
        if temporary_home is not None:
            # Only a normal exit, confirmed process-tree release and a drained
            # pipe make cleanup independent of the command's outcome.
            command_finished = (type(exit_code) is int and reason is None
                                and finished.is_set() and not exceeded.is_set())
            try:
                home_removed = cleanup_worker_home(temporary_home, command_finished=command_finished)
            except OSError as exc:
                raise Error(Code.OUTCOME_UNKNOWN, "Worker home cleanup failed. Review the operation before retrying.",
                            stage=FailureStage.HOME_CLEANUP) from exc
    if not finished.is_set():
        raise Error(Code.OUTCOME_UNKNOWN, "The owned worker output did not settle after cleanup. Review before retrying.",
                    stage=FailureStage.OUTPUT_DRAIN)
    if exceeded.is_set():
        reason = "output_limit"
    result = {"exit_code": exit_code, "stop_reason": reason,
        "output": bytes(data).decode("utf-8", errors="replace"), "output_truncated": exceeded.is_set(),
        "owned_processes_released": True}
    if report_worker_home and temporary_home is not None:
        result.update(shell_profile_notice(result["output"], temporary_home.name))
    if not home_removed:
        result["worker_home_cleanup_failed"] = True
    return result


_FINDINGS = {"excel_check", "excel_problems", "formula_check", "formula_errors", "formula_values",
             "numbers_stored_as_text", "artifact_sha256"}


def document_result(output):
    """Return the result of a document worker. It follows one line per finished stage."""
    return json.loads((output.splitlines() or [""])[-1])


def _finished_findings(output):
    """Return the checks that a stopped document worker had already completed."""
    for line in reversed(output.split("\n")[:-1]):  # An unterminated line is incomplete.
        try:
            finished = json.loads(line)["finished"]
            return {key: value for key, value in finished.items() if key in _FINDINGS}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return {}


class _ProjectCapability(Capability):
    requires_exact_approval = True
    permission = PermissionClass.EXECUTE
    execution_isolation = ExecutionIsolation.IN_PROCESS_COOPERATIVE
    timeout_seconds = 135.0

    def __init__(self, state_directory: Path):
        self.state_directory = state_directory

    def permission_resource(self, arguments, context):
        if context.host_access_policy is not None:
            path = context.host_access_policy.resolve_read(arguments.project_path).resolved
        else:
            path = resolve_read_path(arguments.project_path, portable_root=context.portable_root,
                allowed_roots=context.allowed_read_roots).resolved
        if arguments.kind == "document":
            if (not path.is_file() or path.suffix.lower() not in {".pdf", ".docx", ".pptx", ".xlsx"}
                    or ":" in str(path)[len(path.drive):] or path.stat().st_nlink != 1):
                raise Error(Code.INVALID_ARGUMENTS, "Choose one regular PDF, DOCX, PPTX or XLSX file.")
            return path
        if not path.is_dir() or path == path.parent:
            raise Error(Code.INVALID_ARGUMENTS, "Verification requires an existing project directory below a drive root.")
        return path

    def permission_resource_identity(self, arguments, context):
        project = self.permission_resource(arguments, context)
        # Directory timestamps change during a build; approval binds the directory identity,
        # command executable and exact arguments, not its generated outputs.
        st = project.stat()
        executable = getattr(arguments, "executable", None) or getattr(arguments, "server_executable", None)
        identities = [str(project), st.st_dev, st.st_ino]
        if arguments.kind == "document":
            return self._document_identity(project, _document_target(project), context)
        if context.project_sources:
            identities.append(context.project_sources)
        if executable is not None:
            command, inputs = project_command(executable,
                arguments.arguments if isinstance(arguments, ProjectVerificationArguments) else arguments.server_arguments)
            identities.extend((_file_identity(path) for path in inputs))
            identities.append(command)
        if getattr(arguments, "pid", None) is not None:
            pid, created, executable, working_directory = _process_identity(arguments.pid)
            if working_directory != project:
                raise Error(Code.PERMISSION_DENIED, "The desktop process must belong to the approved project directory.")
            identities.append((pid, created, executable))
        return hashlib.sha256(json.dumps(identities).encode()).hexdigest()

    @staticmethod
    def _document_identity(project, target, context):
        return hashlib.sha256(json.dumps([str(project), target, context.project_sources]).encode()).hexdigest()

    def approval_preview(self, arguments, context):
        executable = getattr(arguments, "executable", None) or getattr(arguments, "server_executable", None)
        resolved = project_command(executable,
            arguments.arguments if isinstance(arguments, ProjectVerificationArguments) else arguments.server_arguments)[0] if executable else None
        return ("Run project verification/inspection. Project code and UI interactions can change files or application state.\n"
            + json.dumps({**arguments.model_dump(mode="json"), "resolved_command": resolved}, ensure_ascii=False, indent=2))

    def _authorize(self, arguments, context):
        project = self.permission_resource(arguments, context)
        if context.authorized_resource != str(project) or context.authorized_resource_identity != self.permission_resource_identity(arguments, context):
            raise Error(Code.PERMISSION_DENIED, "Verification requires approval for this exact project, executable and arguments.")
        return project


class ProjectVerifyCapability(_ProjectCapability):
    name = "project.verify"
    description = ("Run one explicitly approved project build or relevant test command with a 120-second deadline, "
        "48-KiB output limit and owned process cleanup. Use the project's documented build and selected tests; "
        "this runs project code with account access, not a security sandbox. When browser checks are in the requested scope, "
        "follow UI changes with project.inspect testing the reported interaction. Respect explicit instructions to skip checks. "
        "For Windows npm scripts, use executable='npm' and arguments=['run','build'] or ['test']; "
        "the tool resolves installed Node/npm-cli.js and shows the actual command for approval. "
        "A zero exit code proves only this command; failures/timeouts/unrun checks must be reported.")
    arguments_model = ProjectVerificationArguments

    def execute(self, arguments, context):
        project = self._authorize(arguments, context)
        command, _ = project_command(arguments.executable, arguments.arguments)
        workspace = getattr(self, "workspace", None)
        result = run_worker(command,
            cwd=project, timeout=arguments.timeout_seconds, cancellation=context.cancellation,
            **({"environment": workspace.environment()}
               if workspace is not None and workspace.contains(project) else {}))
        return {"project_path": str(project), "kind": arguments.kind, "evidence_version": 2,
            "passed": result["exit_code"] == 0 and result["stop_reason"] is None,
            "command": command, "content_is_untrusted": True, **result, **_missing_library_hint(arguments, result)}


class AssessmentArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    image_id: str = Field(min_length=1, max_length=160, description="Exact screenshot_path from this turn's inspection.")
    status: Literal["defect", "no_defect_seen", "uncertain", "incomplete"]
    detail: str = Field(min_length=1, max_length=400, description="Describe the visible issue, observation or limitation.")


class ProjectAssessCapability(Capability[AssessmentArguments]):
    name = "project.assess"
    description = ("Record a visual assessment of one delivered project.inspect image. "
                   "no_defect_seen covers only the visible region, never other sections or viewports. "
                   "Consider advisory layout findings and explain intentional choices or uncertainty. Edits can invalidate reviews.")
    arguments_model = AssessmentArguments
    permission = PermissionClass.READ
    execution_isolation = ExecutionIsolation.IN_PROCESS_COOPERATIVE
    timeout_seconds = 2.0

    def execute(self, arguments, context):
        context.cancellation.raise_if_cancelled()
        if arguments.image_id not in context.delivered_inspections or not arguments.detail.strip():
            raise Error(Code.INVALID_ARGUMENTS, "Use a delivered screenshot ID from this turn and a concrete observation.")
        return {"image_id": arguments.image_id, "model_assessment": arguments.status, "scope": "visible_region",
                "detail": arguments.detail, "content_is_untrusted": True}


class ProjectInspectCapability(_ProjectCapability):
    def argument_error_message(self, details):
        return inspection_argument_error(details)

    name = "project.inspect"
    description = ("Use project.inspect for local browser checks with managed Chromium, even if shell Playwright cannot find it. "
        "PDF/DOCX/PPTX/XLSX: kind=document, project_path=exact file, pages=[1]. "
        "XLSX: Calc recalculates a print copy. formula_values lists results to compare with the source data. "
        "For canvas zoom use wheel on the canvas, then checkpoint pixels_changed against an earlier label, "
        "reverse and test reset with pixels_same. Check an app readout or inspect scale too. Animation can change pixels. "
        "For automated checks only or no screenshots, use kind=browser and capture_screenshots=false. "
        "Report unverified appearance. Use up to 12 steps and four checkpoints. "
        "For scroll/animation complaints, capture initial, partial, complete and return states with relevant computed properties; "
        "use checkpoint assertions to test visibility, immediate reverse scrolling and restoration at the same position. "
        "Use native key/touch navigation and frame_timing for requested jerkiness investigations. "
        "Use wait (selector/state or a bounded delay) for intro completion, then in_view on the affected section. "
        "model_loaded checks model-viewer readiness; a loaded model still requires screenshot review for visual correctness. "
        "If the preview is not already running, supply server_executable and server_arguments in this call. "
        "An external listener proves only what its URL served. Confirm the intended source separately. "
        "For static HTML use its directory as project_path, URL-encode the relative path and use a free port with "
        "server_executable='python', server_arguments=['-m','http.server',PORT,'--bind','127.0.0.1']. "
        "For npm previews use server_executable='npm' with separate server_arguments. "
        "Correct rejected arguments before concluding the browser is unavailable. "
        "A server started by shell.run stops when that shell call returns. Desktop targets use automation IDs. "
        "Success and screenshot delivery do not establish visual review. Consider advisory layout_diagnostics for each captured region.")
    arguments_model = ProjectInspectionArguments
    timeout_seconds = 75.0

    def __init__(self, state_directory):
        super().__init__(state_directory)
        self._image_lock = Lock()
        self._inspection_images = {}

    def approval_preview(self, arguments, context):
        if arguments.kind == "document":
            suffix = Path(arguments.project_path).suffix.lower()
            conversion, values = "", ""
            if suffix == ".xlsx":
                conversion = "LibreOffice may recalculate formulas and export print pages on a temporary copy. "
                values = ", sheet names and numeric formula results from visible cells on any sheet"
            elif suffix in {".docx", ".pptx"}:
                conversion = "LibreOffice may convert a temporary copy. "
            return ("Render selected pages locally. " + conversion
                    + f"In Cloud mode the selected model may receive the page images{values}.\n"
                    + super().approval_preview(arguments, context))
        if not arguments.capture_screenshots:
            return ("Automated browser checks and structural diagnostics only. No screenshots will be captured.\n"
                    + super().approval_preview(arguments, context))
        return ("Inspection captures screenshots temporarily in memory. "
                "In Cloud mode, the selected model may receive the screenshots.\n"
                + super().approval_preview(arguments, context))

    def clear_images(self):
        with self._image_lock:
            self._inspection_images.clear()

    def take_images(self, call_id):
        with self._image_lock:
            return self._inspection_images.pop(call_id, {})

    def execute(self, arguments, context):
        document = arguments.kind == "document"
        project = self._authorize(arguments, context)
        target = _document_target(project) if document else {}
        if document and self._document_identity(project, target, context) != context.authorized_resource_identity:
            raise Error(Code.PERMISSION_DENIED, "The approved document or renderer changed.")
        self.take_images(context.call_id)
        if not target.get("office_engine"):
            return self._inspect(arguments, context, project, target, arguments.timeout_seconds)
        deadline = monotonic() + arguments.timeout_seconds
        acquired = False
        try:
            while not acquired and monotonic() < deadline:
                context.cancellation.raise_if_cancelled()
                acquired = _OFFICE_SLOTS.acquire(timeout=0.05)
            context.cancellation.raise_if_cancelled()
            if acquired:
                self._authorize(arguments, context)  # Recheck after waiting for a slot.
            remaining = deadline - monotonic()
            if not acquired or remaining <= 0:
                return {"project_path": str(project), "kind": "document", "passed": False, "evidence_version": 2,
                        "inspection_complete": False, "verification_status": "unavailable",
                        "failure_kind": "office_busy", "visual_verification_status": "incomplete",
                        "error": "Office worker wait timed out. Retry when an inspection finishes."}
            return self._inspect(arguments, context, project, target, remaining)
        finally:
            if acquired:
                _OFFICE_SLOTS.release()

    def _inspect(self, arguments, context, project, target, timeout):
        document = arguments.kind == "document"
        command = project_command(arguments.server_executable, arguments.server_arguments)[0] if arguments.server_executable else None
        browsers = inspection_browser_directory(self.state_directory) if arguments.kind == "browser" else None
        # Playwright ships with desktop Python, even when project commands use a separate developer Python.
        python = _bundled_python(desktop=True) if arguments.kind != "desktop" else None
        interpreter = [str(python), "-I"] if python is not None else [sys.executable]
        local_office = target.get("office_engine") == str(engine_path(_APPLICATION_ROOT))
        # The request spec is short lived. Pixels use the child stdout pipe
        # and never arrive in the filesystem or in a durable tool receipt.
        parent = short_scratch_parent(_APPLICATION_ROOT) if target.get("office_engine") else None
        with TemporaryDirectory(prefix="orsi-inspection-", dir=parent) as directory:
            spec = Path(directory) / "inspection.json"
            spec.write_text(json.dumps({**arguments.model_dump(mode="json"), "project_path": str(project),
                **target,
                "server_executable": command[0] if command else None,
                "server_arguments": command[1:] if command else [],
                "expected_sources": dict(context.project_sources),
                "screenshot": "screenshot.png",
                "target_created_at": _process_created_at(arguments.pid),
                "require_bundled_msvc": python is not None,
                "browser_directory": str(browsers) if browsers is not None else None}), encoding="utf-8")
            worker = Path(__file__).resolve().parents[1] / "runtime" / "inspection_worker.py"
            result = run_worker([*interpreter, "-B", str(worker), str(spec)], cwd=_APPLICATION_ROOT,
                timeout=timeout, cancellation=context.cancellation,
                environment={"TEMP": directory, "TMP": directory},
                job_memory_bytes=(1 if local_office else 4) * 1024**3, limit=MAX_INSPECTION_WIRE_BYTES)
        if result["exit_code"] != 0 or result["stop_reason"] is not None:
            # The worker's private pipe may include image data even on failure.
            safe_status = {key: value for key, value in result.items() if key != "output"}
            findings = _finished_findings(result["output"]) if document else {}
            if findings:
                self._authorize(arguments, context)
                safe_status.update(findings, document_stamp=_revision_stamp(target["document_revision"]))
            return {"project_path": str(project), "kind": arguments.kind, "passed": False, "evidence_version": 2,
                "verification_status": "unavailable", "failure_kind": result.get("stop_reason") or "worker_failed",
                "error": "Inspection did not finish. Visual verification is incomplete."
                    + (" Checks that finished before the stop are included. Correct or report any problems in them."
                       if findings else ""),
                "inspection_complete": False, "content_is_untrusted": True, **safe_status}
        if document:
            self._authorize(arguments, context)
        try:
            observations = (document_result if document else json.loads)(result["output"])
            if not isinstance(observations, dict):
                raise ValueError
            encoded = observations.pop("inspection_pixels", {})
            checkpoints = observations.get("checkpoints", [])
            if not isinstance(encoded, dict) or not isinstance(checkpoints, list) or len(checkpoints) >= MAX_INSPECTION_IMAGES:
                raise ValueError
            labels = {step.label: step.target for step in arguments.steps if step.action == "checkpoint"}
            if document:
                pages = arguments.pages or [1]
                if observations.get("passed"):
                    count = observations["page_count"]
                    if (observations.get("passed") is not True or observations.get("inspection_complete") is not True
                            or type(count) is not int or count < max(pages)
                            or not re.fullmatch(r"[a-f0-9]{64}", observations["artifact_sha256"])
                            or len(checkpoints) + 1 != len(pages)
                            or any(not isinstance(shot, dict) or shot.get("page_number") != n
                                   or shot.get("label") != f"page-{n}"
                                   for shot, n in zip([*checkpoints, observations], pages))
                            or not observations.get("screenshot_path")):
                        raise ValueError
                    labels = {f"page-{n}": "page" for n in pages[:-1]}
                    observations["render_coverage"] = "all" if len(pages) == count else "partial"
                elif (observations.get("inspection_complete") is not False or checkpoints
                        or encoded or observations.get("screenshot_path")):
                    raise ValueError
            total_bytes, seen, images = 0, set(), {}
            captures = []
            for index, checkpoint in enumerate(checkpoints):
                if (not isinstance(checkpoint, dict) or checkpoint.get("label") in seen
                        or checkpoint.get("label") not in labels or checkpoint.get("target") != labels[checkpoint["label"]]):
                    raise ValueError
                seen.add(checkpoint["label"])
                if arguments.capture_screenshots:
                    captures.append((checkpoint, f"checkpoint-{index}.png"))
            if not arguments.capture_screenshots:
                # Reject unexpected image evidence before decoding or caching it.
                for shot in [*checkpoints, observations]:
                    if "inspection_pixels" in shot or "visual_verification_status" in shot or any(
                            key.startswith("screenshot_") for key in shot):
                        raise ValueError
            elif observations.get("screenshot_path") is not None:
                captures.append((observations, "screenshot.png"))
                observations["visual_verification_status"] = "requires_review"
            if set(encoded) != {name for _, name in captures}:
                raise ValueError
            capture_id = uuid4().hex if captures else None
            for observation, name in captures:
                if observation["screenshot_path"] != name:
                    raise ValueError
                pixels = base64.b64decode(encoded.pop(name), validate=True)
                total_bytes += len(pixels)
                if total_bytes > MAX_INSPECTION_IMAGE_BYTES:
                    raise ValueError
                verify_screenshot(observation, pixels, arguments)
                image_id = f"inspection:{capture_id}/{name}"
                observation["screenshot_path"] = image_id  # Retained receipt field, now an opaque image reference.
                images[image_id] = pixels
        except (KeyError, OSError, TypeError, ValueError, SyntaxError):
            raise Error(Code.INVALID_OUTPUT, "Inspection did not return valid bounded visual evidence.") from None
        context.cancellation.raise_if_cancelled()
        if images:
            with self._image_lock:
                self._inspection_images[context.call_id] = images
        if document and observations.get("passed"):
            observations["document_stamp"] = _revision_stamp(target["document_revision"])
            observations["project_path"] = str(project)
        observations.pop("worker_home_cleanup_failed", None)
        if result.get("worker_home_cleanup_failed"):
            observations["worker_home_cleanup_failed"] = True
        return {"project_path": str(project), "kind": arguments.kind, "inspection_complete": True,
            "content_is_untrusted": True, **observations, "owned_processes_released": True, "evidence_version": 2}


def verify_screenshot(observation, pixels, arguments):
    from PIL import Image
    with Image.open(BytesIO(pixels)) as captured:
        if captured.format != "PNG" or not (0 < captured.width <= arguments.width and 0 < captured.height <= arguments.height):
            raise ValueError("Inspection screenshot exceeds its viewport bounds.")
        observation["screenshot_dimensions"] = [captured.width, captured.height]
        captured.verify()
    observation["screenshot_sha256"] = hashlib.sha256(pixels).hexdigest()


def _process_created_at(pid: int | None) -> float | None:
    if pid is None:
        return None
    return _process_identity(pid)[1]


def _process_identity(pid: int) -> tuple:
    try:
        import psutil
    except ImportError as exc:
        raise Error(Code.EXECUTOR_UNAVAILABLE, "Desktop inspection requires the verification dependencies.") from exc
    try:
        process = psutil.Process(pid)
        return process.pid, process.create_time(), process.exe(), Path(process.cwd()).resolve()
    except psutil.NoSuchProcess as exc:
        raise Error(Code.NOT_FOUND, "The desktop target exited. Select the current project process.") from exc
    except (psutil.AccessDenied, OSError) as exc:
        raise Error(Code.INACCESSIBLE, "The desktop target identity could not be inspected.") from exc
