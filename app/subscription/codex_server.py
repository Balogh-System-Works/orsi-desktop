"""One Codex process for every thread of a profile, spoken to over its standard streams."""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout
import json
import logging
import os
from queue import Empty, SimpleQueue
from subprocess import TimeoutExpired
from threading import Lock, RLock, Thread
from time import monotonic

from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.runtime.owned_process import ProcessOwnershipError, start_owned_process
from app.state.atomic import replace_state_file
from app.subscription.codex_install import (
    SETTINGS, check_version, direct_catalog, environment, find_codex, no_logs, overrides, prepare_home,
)

log = logging.getLogger(__name__)
CLOSED = "orsi/closed"
VIOLATION = "orsi/violation"
_MAX_LINE_BYTES = 128 * 1024 * 1024
_MEMORY_BYTES = 4 * 1024 * 1024 * 1024


def unavailable(message="Codex stopped unexpectedly. Try again."):
    return CloudInferenceError(message, code=CloudErrorCode.PROVIDER_UNAVAILABLE, retryable=True)


class CodexRequestError(CloudInferenceError):
    """Codex refused a call. Its own wording is never shown, logged or saved."""

    def __init__(self, method, code=None):
        self.method, self.rpc_code = method, code
        super().__init__("Codex could not complete this request. Try again.", code=CloudErrorCode.BAD_REQUEST)


def run_codex(command, *, cwd, env, timeout, cancelled=lambda: False):
    """Read the output of one short Codex command."""
    read_fd, write_fd = os.pipe()
    chunks, process = [], None
    try:
        process = start_owned_process(command, cwd=cwd, env=env, stdout=write_fd, job_memory_bytes=_MEMORY_BYTES)
    finally:
        os.close(write_fd)
        if process is None:
            os.close(read_fd)

    def read():
        with os.fdopen(read_fd, "rb") as stream:
            while chunk := stream.read(1 << 16):
                chunks.append(chunk)
    reader = Thread(target=read, name="orsi-codex-output", daemon=True)
    reader.start()
    deadline = monotonic() + timeout
    try:
        while True:
            try:
                code = process.wait(timeout=0.1)
                break
            except TimeoutExpired:
                if cancelled() or monotonic() >= deadline:
                    raise unavailable("Codex did not answer in time. Try again.") from None
        reader.join(timeout=5)
        if code != 0 or reader.is_alive():
            raise unavailable()
        return b"".join(chunks)
    finally:
        process.close()


class CodexServer:
    """A running `codex app-server`. Threads get their own message queues, so they never wait for each other."""

    def __init__(self, process, write_fd, read_fd):
        self._process, self._write_fd = process, write_fd
        self._write_lock, self._lock = Lock(), RLock()
        self._next_id = 0
        self._pending, self._routes, self._ended = {}, {}, set()
        self._listeners = []
        self._alive = True
        self.limits = {}
        self.workspace = None
        self._reader = Thread(target=self._read, args=(read_fd,), name="orsi-codex-reader", daemon=True)
        self._reader.start()

    @classmethod
    def start(cls, home, *, settings=None, executable=None, cancelled=lambda: False):
        executable = executable or find_codex()
        workspace = prepare_home(home)
        env = environment(home)
        try:
            raw = run_codex([str(executable), "debug", "models"], cwd=workspace, env=env, timeout=30, cancelled=cancelled)
            catalog, limits = direct_catalog(raw)
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            log.warning("The Codex model list could not be prepared (%s).", type(error).__name__)
            raise unavailable("Codex could not start. Update Codex, then try again.") from None
        path = home / "models.json"
        temporary = home / f"models.{os.getpid()}.tmp"
        temporary.write_text(json.dumps(catalog), encoding="utf-8")
        replace_state_file(temporary, path)
        command = [str(executable), "app-server", *overrides({"model_catalog_json": str(path), "log_dir": str(no_logs(home)),
                                                               **SETTINGS, **(settings or {})})]
        child_in, parent_in = os.pipe()
        parent_out, child_out = os.pipe()
        try:
            process = start_owned_process(command, cwd=workspace, env=env, stdin=child_in, stdout=child_out,
                                          job_memory_bytes=_MEMORY_BYTES)
        except (OSError, ProcessOwnershipError):
            os.close(parent_in)
            os.close(parent_out)
            raise unavailable("Codex could not start. Try again.") from None
        finally:
            os.close(child_in)
            os.close(child_out)
        server = cls(process, parent_in, parent_out)
        server.limits, server.workspace = limits, workspace
        try:
            hello = server.request("initialize", {
                "clientInfo": {"name": "orsi_desktop", "title": "O.R.S.I. Desktop", "version": "1"},
                "capabilities": {"experimentalApi": True}})
            check_version(hello.get("userAgent"))
            server.send({"method": "initialized"})
        except BaseException:
            server.close()
            raise
        return server

    @property
    def alive(self):
        return self._alive

    def listen(self, observer):
        """Receive the messages that belong to the account and not to one thread."""
        with self._lock:
            self._listeners.append(observer)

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

    def request(self, method, params=None, *, timeout=30, cancelled=lambda: False):
        future = Future()
        with self._lock:
            if not self._alive:
                raise unavailable()
            self._next_id += 1
            identity = self._next_id
            self._pending[identity] = future
        try:
            self.send({"id": identity, "method": method, "params": params if params is not None else {}})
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
                        raise CloudInferenceError("Codex did not answer in time. Try again.",
                                                  code=CloudErrorCode.TIMEOUT, retryable=True) from None
        finally:
            with self._lock:
                self._pending.pop(identity, None)
        if "error" in reply:
            error = reply["error"] if isinstance(reply["error"], dict) else {}
            log.warning("Codex refused %s (code=%s).", method, error.get("code") if type(error.get("code")) is int else None)
            raise CodexRequestError(method, error.get("code"))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def answer(self, request_id, text, *, success=True):
        self.send({"id": request_id, "result": {"success": success, "contentItems": [{"type": "inputText", "text": text}]}})

    def open_thread(self, **options):
        """Start a conversation that Codex keeps in memory only and gives no access to this PC."""
        reply = self.request("thread/start", {
            "cwd": str(self.workspace), "ephemeral": True, "environments": [], "sandbox": "read-only",
            "approvalPolicy": "untrusted", "approvalsReviewer": "user", "modelProvider": "openai",
            "experimentalRawEvents": True, **options})
        thread = reply.get("thread")
        identity = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(identity, str) or reply.get("modelProvider") != "openai":
            raise unavailable()
        if reply.get("instructionSources"):
            # Personal instructions for Codex would speak with the user's voice in every chat.
            self.end_thread(identity)
            raise CloudInferenceError("Codex loaded instructions that do not belong to O.R.S.I. Nothing was sent.",
                                      code=CloudErrorCode.BAD_REQUEST)
        return identity

    def events(self, thread_id):
        with self._lock:
            if not self._alive:
                raise unavailable()
            return self._routes.setdefault(thread_id, SimpleQueue())

    def end_thread(self, thread_id, turn_id=None):
        """Stop and forget a conversation without waiting for Codex."""
        with self._lock:
            self._routes.pop(thread_id, None)
            self._ended.add(thread_id)
        try:
            if turn_id is not None:
                self._send_unwatched("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
            self._send_unwatched("thread/unsubscribe", {"threadId": thread_id})
        except CloudInferenceError:
            pass  # Its process is gone, and the conversation with it.

    def _send_unwatched(self, method, params):
        with self._lock:
            self._next_id += 1
            identity = self._next_id
        self.send({"id": identity, "method": method, "params": params})

    def _read(self, read_fd):
        try:
            with os.fdopen(read_fd, "rb", buffering=1 << 20) as stream:
                while line := stream.readline(_MAX_LINE_BYTES + 1):
                    if len(line) > _MAX_LINE_BYTES:
                        raise ValueError
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self._receive(message)
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            log.warning("The Codex connection ended (%s).", type(error).__name__)
        finally:
            self._stopped()

    def _receive(self, message):
        method, identity = message.get("method"), message.get("id")
        if not isinstance(method, str):
            with self._lock:
                future = self._pending.get(identity)
            if future is not None and not future.done():
                future.set_result(message)
            return
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        thread_id = params.get("threadId")
        if identity is not None and method != "item/tool/call":
            # Approvals, questions and commands of Codex itself. O.R.S.I. answers none of them.
            self._refuse(identity)
            message = {"method": VIOLATION, "params": params}
        if not isinstance(thread_id, str):
            for observer in tuple(self._listeners):
                try:
                    observer(method, params)
                except Exception:
                    log.warning("A Codex account observer failed.")
            return
        with self._lock:
            route = None if thread_id in self._ended else self._routes.setdefault(thread_id, SimpleQueue())
        if route is not None:
            route.put(message)
        elif identity is not None and method == "item/tool/call":
            self._refuse(identity)

    def _release_input(self):
        """End Codex's input. The caller holds the write lock."""
        descriptor, self._write_fd = self._write_fd, None
        self._write_lock.release()
        if descriptor is not None:
            os.close(descriptor)

    def _refuse(self, identity):
        try:
            self.send({"id": identity, "error": {"code": -32601, "message": "Not available."}})
        except CloudInferenceError:
            pass

    def _stopped(self):
        with self._lock:
            if not self._alive:
                return
            self._alive = False
            pending, self._pending = tuple(self._pending.values()), {}
            routes = tuple(self._routes.values())
            listeners = tuple(self._listeners)
        for future in pending:
            if not future.done():
                future.set_exception(FutureTimeout())
        for route in routes:
            route.put({"method": CLOSED, "params": {}})
        for observer in listeners:
            try:
                observer(CLOSED, {})
            except Exception:
                log.warning("A Codex account observer failed.")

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
            log.warning("Codex could not be confirmed as stopped.")
        if self._write_fd is not None and self._write_lock.acquire(timeout=1):
            self._release_input()  # A write that Codex never read had kept the pipe.
        self._reader.join(timeout=2)


def next_event(events, timeout):
    try:
        return events.get(timeout=timeout)
    except Empty:
        return None
