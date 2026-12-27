"""The user's own Claude Code program, started unchanged and spoken to over its standard streams.

Claude Code signs in, reasons and runs its tools itself. O.R.S.I. never reads its
sign-in. She only chooses its tools, answers its permission requests and offers
some tools of her own.
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import shutil
from subprocess import TimeoutExpired
from threading import Lock, RLock, Thread
from time import monotonic
from uuid import UUID, uuid4

from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.runtime.owned_process import ProcessOwnershipError, start_owned_process

log = logging.getLogger(__name__)
MISSING = "Claude Code is not installed on this PC. Install it from Anthropic, then try again."
CLOSED = "orsi/closed"
OWN_TOOLS = "mcp__orsi__"
_MAX_LINE_BYTES = 128 * 1024 * 1024
_MEMORY_BYTES = 4 * 1024 * 1024 * 1024
_DROPPED_ENVIRONMENT = re.compile(r"(?:ANTHROPIC|CLAUDE)", re.IGNORECASE)
_PERMISSIONS = ("Read", "Glob", "Grep", "Write", "Edit", "Bash", "PowerShell", "WebSearch", "WebFetch")


def unavailable(message="Claude Code stopped unexpectedly. Try again."):
    return CloudInferenceError(message, code=CloudErrorCode.PROVIDER_UNAVAILABLE, retryable=True)


def find_claude(environ=None):
    """Return the installed program. The current folder is never searched."""
    environ = os.environ if environ is None else environ
    folders = [Path(entry.strip('"')) for entry in environ.get("PATH", "").split(os.pathsep) if entry.strip('"')]
    if environ.get("USERPROFILE"):
        folders.append(Path(environ["USERPROFILE"]) / ".local" / "bin")
    for folder in folders:
        if not folder.is_absolute():
            continue
        try:
            if (folder / "claude.exe").is_file():
                return (folder / "claude.exe").resolve(strict=True)
        except OSError:
            continue
    raise CloudInferenceError(MISSING, code=CloudErrorCode.PROVIDER_UNAVAILABLE)


def config_folder(environ=None):
    environ = os.environ if environ is None else environ
    return Path(environ.get("CLAUDE_CONFIG_DIR") or Path(environ.get("USERPROFILE") or Path.home()) / ".claude")


def environment(environ=None):
    """The user's own sign-in, but no key or address that would bill or send the work elsewhere."""
    environ = os.environ if environ is None else environ
    values = {key: value for key, value in environ.items() if not _DROPPED_ENVIRONMENT.match(key)}
    if environ.get("CLAUDE_CONFIG_DIR"):
        values["CLAUDE_CONFIG_DIR"] = environ["CLAUDE_CONFIG_DIR"]
    values.update(DISABLE_AUTOUPDATER="1", DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1",
                  CLAUDE_CODE_USE_POWERSHELL_TOOL="1",
                  MCP_TOOL_TIMEOUT="3600000")  # A tool of O.R.S.I. may wait for the user's approval.
    return values


def home_of(profile_root):
    """What O.R.S.I. remembers about Claude for one profile. The sign-in itself is Claude Code's."""
    from app.settings.paths import PATHS
    owner = str(profile_root or "").casefold()
    return PATHS.state / "subscription" / ("claude-" + sha256(owner.encode("utf-8")).hexdigest()[:16])


def forget_home(profile_root):
    home = home_of(profile_root)
    if home.is_dir():
        sweep(home)
        shutil.rmtree(home)


# Claude Code writes long tool output to its own folder, also without saved sessions -----------------

def _session_folders(identity):
    identity = str(UUID(identity))  # Only ever an ID that O.R.S.I. made herself.
    try:
        return [folder for folder in (config_folder() / "projects").glob("*/" + identity) if folder.is_dir()]
    except OSError:
        return []


def forget_session(home, identity):
    """Remove what one session of O.R.S.I. left there, and nothing of the user's own sessions."""
    for folder in _session_folders(identity):
        shutil.rmtree(folder, ignore_errors=True)
        try:
            folder.parent.rmdir()  # Only succeeds when nothing else is in it.
        except OSError:
            pass
    if not _session_folders(identity):
        (Path(home) / "sessions" / identity).unlink(missing_ok=True)


def sweep(home):
    """Finish the cleanup of sessions that a crash interrupted. Their mark names the process that ran them."""
    try:
        marks = list((Path(home) / "sessions").iterdir())
    except OSError:
        return
    for mark in marks:
        try:
            UUID(mark.name)
            owner = int(mark.read_text(encoding="ascii"))
        except (OSError, ValueError):
            continue
        if owner != os.getpid() and not _running(owner):
            forget_session(home, mark.name)


def _running(pid):
    """Whether this process still exists. When in doubt it does, and its files stay."""
    from app.runtime.owned_process import _api
    import ctypes
    api = _api()
    handle = api.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() != 87  # No such process.
    try:
        return api.WaitForSingleObject(handle, 0) != 0
    finally:
        api.CloseHandle(handle)


def deny_rule(folder):
    """Claude Code's form for everything below an absolute folder."""
    path = Path(folder).as_posix()
    return f"Read(//{path[0].lower()}{path[2:]}/**)" if len(path) > 1 and path[1] == ":" else f"Read(/{path}/**)"


def _text(content):
    if isinstance(content, str):
        return content
    parts = [part.get("text", "") if part.get("type") == "text" else f"[{part.get('type', 'content')}]"
             for part in content or () if isinstance(part, dict)]
    return "\n".join(parts)


class ClaudeProcess:
    """One conversation with Claude Code. Its events come in order, tool results also by their ID."""

    def __init__(self, process, write_fd, read_fd, home, identity, own_tools=()):
        self._process, self._write_fd = process, write_fd
        self._write_lock, self._lock = Lock(), RLock()
        self._pending, self._results = {}, {}
        self._next_id = 0
        self._alive = True
        self._own_tools = list(own_tools)
        self.home, self.identity = home, identity
        self.events = SimpleQueue()
        self.hello = {}
        self._reader = Thread(target=self._read, args=(read_fd,), name="orsi-claude-reader", daemon=True)
        self._reader.start()

    @classmethod
    def start(cls, home, *, cwd=None, model=None, effort=None, tools=(), instructions="", own_instructions=False,
              own_tools=(), deny=(), schema=None, cancelled=lambda: False):
        executable = find_claude()
        home = Path(home)
        workspace = home / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (home / "sessions").mkdir(exist_ok=True)
        identity = str(uuid4())
        # Every tool asks, also where the user's own Claude Code settings would allow it without a question.
        settings = {"permissions": {"ask": list(_PERMISSIONS), "deny": list(deny)}}
        command = [str(executable), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                   "--include-partial-messages", "--replay-user-messages", "--no-session-persistence",
                   "--session-id", identity, "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
                   "--disable-slash-commands", "--no-chrome", "--permission-prompt-tool", "stdio",
                   "--permission-mode", "manual", "--settings", json.dumps(settings), "--tools", ",".join(tools)]
        if model:
            command += ["--model", model]
        if effort:
            command += ["--effort", effort]
        if schema is not None:
            command += ["--json-schema", json.dumps(schema)]
        child_in, parent_in = os.pipe()
        parent_out, child_out = os.pipe()
        try:
            (home / "sessions" / identity).write_text(str(os.getpid()), encoding="ascii")
            process = start_owned_process(command, cwd=cwd or workspace, env=environment(), stdin=child_in,
                                          stdout=child_out, job_memory_bytes=_MEMORY_BYTES)
        except (OSError, ProcessOwnershipError):
            os.close(parent_in)
            os.close(parent_out)
            (home / "sessions" / identity).unlink(missing_ok=True)
            raise unavailable("Claude Code could not start. Try again.") from None
        finally:
            os.close(child_in)
            os.close(child_out)
        session = cls(process, parent_in, parent_out, home, identity, own_tools)
        try:
            hello = {"subtype": "initialize", ("systemPrompt" if own_instructions else "appendSystemPrompt"): instructions}
            if own_tools:
                hello["sdkMcpServers"] = ["orsi"]
            session.hello = session.request(hello, cancelled=cancelled)
        except BaseException:
            session.close()
            raise
        return session

    @property
    def alive(self):
        return self._alive

    # Messages to Claude Code -----------------------------------------------------------------------

    def send(self, message):
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
        try:
            with self._write_lock:
                if not self._alive:
                    raise unavailable()
                view = memoryview(data)
                while view:
                    view = view[os.write(self._write_fd, view[:1 << 20]):]
        except OSError:
            self._stopped()
            raise unavailable() from None

    def say(self, content):
        """Add a message of the user, also while Claude is working. Returns the ID that it is read back with."""
        identity = str(uuid4())
        self.send({"type": "user", "uuid": identity, "session_id": self.identity, "parent_tool_use_id": None,
                   "message": {"role": "user", "content": content}})
        return identity

    def request(self, request, *, timeout=30, cancelled=lambda: False):
        future = Future()
        with self._lock:
            if not self._alive:
                raise unavailable()
            self._next_id += 1
            identity = f"orsi-{self._next_id}"
            self._pending[identity] = future
        try:
            self.send({"type": "control_request", "request_id": identity, "request": request})
            deadline = monotonic() + timeout
            while True:
                try:
                    reply = future.result(timeout=0.05)
                    break
                except FutureTimeout:
                    if future.done():
                        raise unavailable() from None
                    if cancelled():
                        from app.runtime.cancellation import TaskCancelled
                        raise TaskCancelled("The request was stopped.") from None
                    if monotonic() >= deadline:
                        raise CloudInferenceError("Claude Code did not answer in time. Try again.",
                                                  code=CloudErrorCode.TIMEOUT, retryable=True) from None
        finally:
            with self._lock:
                self._pending.pop(identity, None)
        if reply.get("subtype") != "success":
            log.warning("Claude Code refused a request (%s).", request["subtype"])
            raise unavailable("Claude Code could not complete this request. Update Claude Code, then try again.")
        value = reply.get("response")
        return value if isinstance(value, dict) else {}

    def _answer(self, request_id, response):
        self.send({"type": "control_response",
                   "response": {"subtype": "success", "request_id": request_id, "response": response}})

    def allow(self, event):
        """Let Claude Code run exactly the request that was checked."""
        self._answer(event["request_id"], {"behavior": "allow", "updatedInput": event["request"]["input"]})

    def deny(self, event, message):
        self._answer(event["request_id"], {"behavior": "deny", "message": message})

    def answer_tool(self, event, text, *, failed=False):
        self._answer(event["request_id"], {"mcp_response": {"jsonrpc": "2.0", "id": event["request"]["message"].get("id"),
            "result": {"content": [{"type": "text", "text": text}], "isError": failed}}})

    def interrupt(self):
        """Stop the current work without waiting for it."""
        try:
            with self._lock:
                self._next_id += 1
                identity = f"orsi-{self._next_id}"
            self.send({"type": "control_request", "request_id": identity, "request": {"subtype": "interrupt"}})
        except CloudInferenceError:
            pass  # It had already ended.

    # Messages from Claude Code -----------------------------------------------------------------------

    def next_event(self, timeout):
        try:
            return self.events.get(timeout=timeout)
        except Empty:
            return None

    def result_of(self, tool_use_id):
        with self._lock:
            future = self._results.setdefault(tool_use_id, Future())
            if not self._alive and not future.done():
                future.set_exception(unavailable())
            return future

    def _read(self, read_fd):
        try:
            with os.fdopen(read_fd, "rb", buffering=1 << 20) as stream:
                while line := stream.readline(_MAX_LINE_BYTES + 1):
                    if len(line) > _MAX_LINE_BYTES:
                        raise ValueError
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self._receive(message)
        except (OSError, ValueError, UnicodeError, RecursionError, CloudInferenceError) as error:
            log.warning("The Claude Code connection ended (%s).", type(error).__name__)
        finally:
            self._stopped()

    def _receive(self, message):
        kind = message.get("type")
        if kind == "control_response":
            reply = message.get("response") if isinstance(message.get("response"), dict) else {}
            with self._lock:
                future = self._pending.get(reply.get("request_id"))
            if future is not None and not future.done():
                future.set_result(reply)
            return
        if kind == "control_request":
            request = message.get("request") if isinstance(message.get("request"), dict) else {}
            if request.get("subtype") == "mcp_message":
                call = request.get("message") if isinstance(request.get("message"), dict) else {}
                if call.get("method") != "tools/call":
                    self._introduce(message["request_id"], call)
                    return
            elif request.get("subtype") != "can_use_tool":
                self.send({"type": "control_response", "response": {
                    "subtype": "error", "request_id": message.get("request_id"), "error": "Not available."}})
                return
        elif kind == "user" and not message.get("isReplay"):
            content = (message.get("message") or {}).get("content")
            for part in content if isinstance(content, list) else ():
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    future = self.result_of(part.get("tool_use_id"))
                    if not future.done():
                        future.set_result((_text(part.get("content")), part.get("is_error") is True))
            return
        self.events.put(message)

    def _introduce(self, request_id, call):
        result = {}
        if call.get("method") == "initialize":
            result = {"protocolVersion": (call.get("params") or {}).get("protocolVersion"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "orsi", "version": "1"}}
        elif call.get("method") == "tools/list":
            result = {"tools": self._own_tools}
        self._answer(request_id, {"mcp_response": {"jsonrpc": "2.0", "id": call.get("id", 0), "result": result}})

    def _stopped(self):
        with self._lock:
            if not self._alive:
                return
            self._alive = False
            waiting = (*self._pending.values(), *self._results.values())
        for future in waiting:
            if not future.done():
                future.set_exception(unavailable())
        self.events.put({"type": CLOSED})

    def _release_input(self):
        descriptor, self._write_fd = self._write_fd, None
        self._write_lock.release()
        if descriptor is not None:
            os.close(descriptor)

    def close(self):
        self._stopped()
        if self._write_lock.acquire(timeout=1):
            self._release_input()
            try:
                self._process.wait(timeout=1)
            except TimeoutExpired:
                pass  # Closing the owned job ends it with everything it started.
        try:
            self._process.close()
        except OSError:
            log.warning("Claude Code could not be confirmed as stopped.")
        if self._write_fd is not None and self._write_lock.acquire(timeout=1):
            self._release_input()
        self._reader.join(timeout=2)
        forget_session(self.home, self.identity)
