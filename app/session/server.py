"""The browser's way to the Desktop: a server on this computer's loopback address only.

Tailscale Serve carries it to other devices of the private network. Being on that network
is never enough: every request except the page and the sign-in needs a signed-in browser.
"""
import asyncio
from collections import deque
import json
import logging
from pathlib import Path
import os
import re
import socket
import subprocess
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import unquote

from app.session.access import MAX_SECONDS, SignInWait
from app.session.events import SessionError

log = logging.getLogger(__name__)
PORT = 47615
COOKIE = "__Host-orsi"
MAX_BODY = 1024 * 1024
BODY_SECONDS = 15
MAX_STREAMS = 30
MAX_FRAME = 64 * 1024
PLAYBACK_BYTES = 12 * 48_000  # Sound a phone may be behind before the call ends.
PING_SECONDS = 15
_STATUS = {"refused": 401, "invalid": 400, "not_found": 404, "stale": 409, "conflict": 409, "busy": 409, "gap": 409,
           "wait": 429, "closed": 503, "unavailable": 503}
_PAGE = Path(__file__).with_name("page")
_FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/text.js": ("text.js", "text/javascript"), "/artwork.js": ("artwork.js", "text/javascript"),
          "/voice.js": ("voice.js", "text/javascript"), "/sound.js": ("sound.js", "text/javascript"),
          "/app.css": ("app.css", "text/css"), "/app.webmanifest": ("app.webmanifest", "application/manifest+json")}
_ICONS = {f"/icon-{side}.png": side for side in (180, 192, 512)}  # An iPhone takes the first, Android the others.
_FONT = Path(__file__).parents[1] / "ui" / "assets" / "fonts" / "Saira.ttf"
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self' blob:; font-src 'self'; manifest-src 'self'; "
                               "form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=()",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
_TAILNET_NAME = re.compile(r"[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){1,4}\.ts\.net")


def tailnet_name():
    """This computer's name in the private network, or None. Reads Tailscale's status, changes nothing."""
    program = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    if not program.is_file():
        return None
    try:
        result = subprocess.run([str(program), "status", "--json", "--peers=false"], capture_output=True, timeout=5,
                                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        name = json.loads(result.stdout)["Self"]["DNSName"].rstrip(".").lower()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return None
    return name if _TAILNET_NAME.fullmatch(name) else None


class Addresses:
    """The only names this server answers to, which also stops other websites from reaching it."""
    def __init__(self, port, find):
        self.local = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.name, self._find, self._looked = None, find, None

    def look(self):
        if self._looked is None or monotonic() - self._looked >= 30:
            self._looked = monotonic()
            self.name = self._find() or self.name

    def origin(self, headers):
        """The origin a request must come from, or None when it is not allowed at all."""
        host = headers.get("host", "").lower()
        forwarded = any(key.startswith(("x-forwarded-", "tailscale-")) or key == "forwarded" for key in headers)
        if host in self.local:
            return None if forwarded else "http://" + host
        # Serve names the user. Requests from the public internet through Funnel have no user.
        if (self.name and host == self.name and headers.get("tailscale-user-login")
                and "tailscale-funnel-request" not in headers):
            return "https://" + host
        return None


def build(host, access, addresses):
    from anyio import CapacityLimiter, to_thread
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response, StreamingResponse
    from starlette.routing import Route, WebSocketRoute
    from starlette.websockets import WebSocketDisconnect

    from app.session.host import MAX_RECORDING, MAX_UPLOAD
    files = {path: ((_PAGE / name).read_bytes(), kind) for path, (name, kind) in _FILES.items()}
    limiter = streams = uploads = None

    async def work(call, *args, **kwargs):
        nonlocal limiter
        limiter = limiter or CapacityLimiter(16)
        return await to_thread.run_sync(lambda: call(*args, **kwargs), limiter=limiter)

    async def body(request, *required, optional=()):
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise SessionError("invalid", "Send JSON.")

        async def read():
            data = bytearray()
            async for chunk in request.stream():
                data += chunk
                if len(data) > MAX_BODY:
                    raise SessionError("invalid", "The request is too large.")
            return bytes(data)
        try:
            values = json.loads(await asyncio.wait_for(read(), BODY_SECONDS))
        except (ValueError, RecursionError, TimeoutError):
            raise SessionError("invalid", "The request could not be read.") from None
        if not isinstance(values, dict) or not set(required) <= values.keys() <= {*required, *optional}:
            raise SessionError("invalid", "The request has unexpected fields.")
        return values

    async def content(request, kind, limit):
        """A file or recording. It may take long on a phone's connection, but not without moving."""
        nonlocal uploads
        uploads = uploads or asyncio.Semaphore(3)
        if request.headers.get("content-type", "") != kind:
            raise SessionError("invalid", "The request could not be read.")
        size = request.headers.get("content-length", "")
        if size.isdecimal() and int(size) > limit:
            raise SessionError("invalid", f"Files can be up to {limit // 1_000_000} MB.")
        data, chunks = bytearray(), aiter(request.stream())
        async with uploads:
            try:
                while True:
                    data += await asyncio.wait_for(anext(chunks), BODY_SECONDS)
                    if len(data) > limit:
                        raise SessionError("invalid", f"Files can be up to {limit // 1_000_000} MB.")
            except StopAsyncIteration:
                return data
            except TimeoutError:
                raise SessionError("invalid", "The upload stopped. Try again.") from None

    def token(request):
        return request.cookies.get(COOKIE, "")

    def cookie(response, value, seconds):
        response.set_cookie(COOKIE, value, max_age=seconds, path="/", secure=True, httponly=True, samesite="strict")
        return response

    async def page(request):
        content, kind = files[request.url.path]
        return Response(content, media_type=kind)

    async def artwork(request):
        """The bundled font, background and icons. They hold nothing personal, so a browser may keep them."""
        from app.session.content import background, icon
        path = request.url.path
        content, kind = (await work(background) if path == "/background" else await work(icon, _ICONS[path]) if path in _ICONS
                         else (await work(_FONT.read_bytes), "font/ttf"))
        return Response(content, media_type=kind, headers={"Cache-Control": "private, max-age=604800"})

    async def picture(request):
        content, kind = await work(host.picture, request.path_params["thread_id"], request.path_params["picture_id"],
                                   full=request.query_params.get("full") == "1")
        return Response(content, media_type=kind)

    async def sign_in(request):
        values = await body(request, "password")
        client = request.headers.get("x-forwarded-for", "local").split(",")[-1].strip()[:64]
        signed_in = await work(access.sign_in, values["password"], client)
        access.sign_out(token(request))  # A browser holds one session at a time.
        return cookie(JSONResponse({"signed_in": True}), signed_in, MAX_SECONDS)

    async def sign_out(request):
        await body(request)
        access.sign_out(token(request))
        return cookie(JSONResponse({"signed_in": False}), "", 0)

    async def snapshot(request):
        return JSONResponse(await work(host.snapshot))

    async def messages(request):
        return JSONResponse(await work(host.history, request.path_params["thread_id"],
                                       cursor=request.query_params.get("cursor")))

    async def start(request):
        values = await body(request, "text", "request_id", "generation", optional=("thread_id", "files"))
        return JSONResponse(await work(host.start, values.pop("text"), **values))

    async def choose(request):
        values = await body(request, "generation", "model", "reasoning", optional=("thread_id",))
        return JSONResponse(await work(host.choose, values.pop("model"), values.pop("reasoning"), **values))

    async def cancel(request):
        values = await body(request, "run_id")
        return JSONResponse(await work(host.cancel, request.path_params["thread_id"], values["run_id"]))

    async def guide(request):
        values = await body(request, "run_id", "text", "request_id")
        return JSONResponse(await work(host.guide, request.path_params["thread_id"], **values))

    async def decide(request):
        values = await body(request, "run_id", "approval_id", "approved")
        return JSONResponse(await work(host.decide, request.path_params["thread_id"], values["run_id"],
                                       values["approval_id"], values["approved"]))

    async def upload(request):
        data = await content(request, "application/octet-stream", MAX_UPLOAD)
        return JSONResponse(await work(host.upload, data, unquote(request.headers.get("x-file-name", "")),
                                       thread_id=request.query_params.get("thread_id")))

    async def drop(request):
        await body(request)
        return JSONResponse(await work(host.drop, request.path_params["file_id"]))

    async def transcribe(request):
        data = await content(request, "audio/wav", MAX_RECORDING)
        return JSONResponse(await work(host.transcribe, data, thread_id=request.query_params.get("thread_id")))

    async def voice(socket):
        """One Live conversation. Sound travels as binary messages in both directions, everything else as JSON."""
        signed_in, loop, changed = token(socket), asyncio.get_running_loop(), asyncio.Event()
        if not access.valid(signed_in):
            await socket.close(1008)
            return
        await socket.accept()
        waiting, behind = deque(), 0

        def put(item):
            nonlocal behind
            if isinstance(item, bytes):
                behind += len(item)
            elif item["kind"] == "interrupt":  # What was not played yet is not wanted anymore.
                kept = [other for other in waiting if not isinstance(other, bytes)]
                waiting.clear()
                waiting.extend(kept)
                behind = 0
            waiting.append(item)
            changed.set()

        def on_loop(call, *values):
            try:
                loop.call_soon_threadsafe(call, *values)
            except RuntimeError:
                pass  # The server has already stopped.

        def wake():
            on_loop(changed.set)

        async def speak():
            nonlocal behind
            while access.valid(signed_in, used=False):
                changed.clear()
                while waiting:
                    if behind > PLAYBACK_BYTES:
                        return "The connection is too slow for voice."
                    item = waiting.popleft()
                    if isinstance(item, bytes):
                        behind -= len(item)
                        await socket.send_bytes(item)
                        continue
                    await socket.send_text(json.dumps(item))
                    if item["kind"] == "ended":
                        return None
                await changed.wait()
            return "You were signed out."

        async def listen():
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    return None
                if (sound := message.get("bytes")) is not None:
                    if len(sound) % 2 or not call.feed(sound):
                        return "O.R.S.I. can't keep up with the sound. Start voice again."
                    continue
                values = json.loads(message.get("text") or "")
                action, args = values["do"], values.get("with", [])
                if [action, *(type(value) for value in args)] != ["mute", bool]:
                    return "Voice ended."
                await work(host.use_voice, call, action, *args)

        call = reason = None
        try:
            asked = json.loads(await asyncio.wait_for(socket.receive_text(), BODY_SECONDS))
            if not isinstance(asked, dict) or not {"generation", "model"} <= asked.keys() <= {
                    "generation", "model", "thread_id"}:
                raise SessionError("invalid", "The request has unexpected fields.")
            call = await work(host.open_voice, lambda item: on_loop(put, item), **asked)
            access.listen(wake)
            jobs = [asyncio.create_task(speak()), asyncio.create_task(listen())]
            try:
                done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                reason = done.pop().result()
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        except SessionError as error:
            reason = str(error)
        except (WebSocketDisconnect, TimeoutError, ValueError, KeyError, TypeError, RuntimeError):
            reason = "Voice ended."
        finally:
            access.unlisten(wake)
            if call is not None:
                try:
                    await asyncio.shield(work(host.use_voice, call, "end"))
                except SessionError:
                    pass  # The profile was locked, which ended the call.
        try:
            if reason:
                await socket.send_text(json.dumps({"kind": "ended", "message": reason}))
            await socket.close()
        except (WebSocketDisconnect, RuntimeError):
            pass  # The client left first.

    async def events(request):
        nonlocal streams
        streams = set() if streams is None else streams
        if len(streams) >= MAX_STREAMS:
            raise SessionError("busy", "Too many open connections.")
        cursor = request.headers.get("last-event-id") or request.query_params.get("cursor", "")
        host.events.read(cursor)  # Refuse a gap with a normal answer before the stream opens.
        signed_in, loop, changed = token(request), asyncio.get_running_loop(), asyncio.Event()

        def wake():
            try:
                loop.call_soon_threadsafe(changed.set)
            except RuntimeError:
                pass  # The server has already stopped.

        async def stream(cursor=cursor):
            streams.add(changed)
            host.events.listen(wake)
            access.listen(wake)
            try:
                yield ": open\n\n"
                while access.valid(signed_in, used=False):
                    changed.clear()
                    found = host.events.read(cursor)
                    for event in found:
                        yield f"id: {event.cursor}\nevent: {event.kind}\ndata: {json.dumps(event.data)}\n\n"
                        cursor = event.cursor
                    if not found:
                        try:
                            await asyncio.wait_for(changed.wait(), PING_SECONDS)
                        except TimeoutError:
                            yield ": ping\n\n"
                yield "event: signed_out\ndata: {}\n\n"
            except SessionError as error:
                yield f"event: {error.code}\ndata: {{}}\n\n"
            finally:
                host.events.unlisten(wake)
                access.unlisten(wake)
                streams.discard(changed)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    def failed(error):
        response = JSONResponse({"error": error.code, "message": str(error)}, status_code=_STATUS.get(error.code, 503))
        if isinstance(error, SignInWait):
            response.headers["Retry-After"] = str(error.seconds)
        return response

    def guarded(handler, *, open_to_all=False):
        async def handle(request):
            try:
                if not open_to_all and not access.valid(token(request)):
                    raise SessionError("refused", "Sign in first.")
                return await handler(request)
            except SessionError as error:
                return failed(error)
            except Exception as error:
                log.warning("A browser request failed (%s).", type(error).__name__)
                return failed(SessionError("unavailable", "O.R.S.I. could not do that."))
        return handle

    application = Starlette(routes=[
        *(Route(path, guarded(page, open_to_all=True), methods=["GET"]) for path in files),
        *(Route(path, guarded(artwork, open_to_all=True), methods=["GET"]) for path in ("/background", "/saira.ttf", *_ICONS)),
        Route("/api/sign-in", guarded(sign_in, open_to_all=True), methods=["POST"]),
        Route("/api/sign-out", guarded(sign_out), methods=["POST"]),
        Route("/api/snapshot", guarded(snapshot), methods=["GET"]),
        Route("/api/events", guarded(events), methods=["GET"]),
        Route("/api/messages", guarded(start), methods=["POST"]),
        Route("/api/model", guarded(choose), methods=["POST"]),
        Route("/api/files", guarded(upload), methods=["POST"]),
        Route("/api/files/{file_id}/drop", guarded(drop), methods=["POST"]),
        Route("/api/transcriptions", guarded(transcribe), methods=["POST"]),
        WebSocketRoute("/api/voice", voice),
        Route("/api/threads/{thread_id}/messages", guarded(messages), methods=["GET"]),
        Route("/api/threads/{thread_id}/pictures/{picture_id}", guarded(picture), methods=["GET"]),
        Route("/api/threads/{thread_id}/cancel", guarded(cancel), methods=["POST"]),
        Route("/api/threads/{thread_id}/guidance", guarded(guide), methods=["POST"]),
        Route("/api/threads/{thread_id}/decision", guarded(decide), methods=["POST"]),
    ])
    application.router.redirect_slashes = False

    async def checked(scope, receive, send):
        """Check where a request comes from before anything else looks at it."""
        if scope["type"] not in ("http", "websocket"):
            return
        names = [key.decode("latin-1") for key, _ in scope["headers"]]
        headers = {key.decode("latin-1"): value.decode("latin-1") for key, value in scope["headers"]}
        asked = headers.get("host", "").lower()
        if asked.endswith(".ts.net") and asked != addresses.name:
            await work(addresses.look)  # Tailscale may have started later, or the computer was renamed.
        origin = addresses.origin(headers)
        reading = scope.get("method") == "GET"  # Opening a socket needs the exact origin, like a change.
        # Another site may link to the page, but never call anything behind it.
        linked = reading and scope["path"] == "/" and headers.get("sec-fetch-mode") == "navigate"
        allowed = (origin is not None and names.count("host") == 1 and names.count("origin") <= 1
                   and (linked or headers.get("sec-fetch-site", "none") in ("same-origin", "none"))
                   and (headers.get("origin", origin) == origin if reading else headers.get("origin") == origin))

        # Some browsers don't count a socket of the same address as 'self'.
        connect = "connect-src 'self'" + (" " + origin.replace("http", "ws", 1) if origin else "")

        async def sending(message):
            if message["type"] == "http.response.start":
                chosen = {key for key, _ in message["headers"]}
                message["headers"] = [*message["headers"], *(
                    (key.lower().encode(), value.replace("connect-src 'self'", connect).encode())
                    for key, value in _HEADERS.items() if key.lower().encode() not in chosen)]
            await send(message)
        if not allowed and scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if not allowed:
            await JSONResponse({"error": "forbidden", "message": "This address is not allowed."}, 403)(scope, receive, sending)
            return
        await application(scope, receive, sending if scope["type"] == "http" else send)
    return checked


class WebServer:
    """One listener for one unlocked profile. Nothing listens while access is off."""
    def __init__(self, host, access):
        self.access, self.port = access, PORT
        self._host = host
        self._lock = Lock()
        self._thread = self._server = self._ending = None
        self.addresses = Addresses(self.port, tailnet_name)
        self.state = "off"  # off, starting, on, or port when another program holds it.
        self._closed = False

    def apply(self):
        """Follow the current choice."""
        with self._lock:
            if self.access.enabled and not self._closed:
                if self._thread is None or not self._thread.is_alive() or self._ending.is_set():
                    previous, self._ending, self.state = self._thread, Event(), "starting"
                    self._thread = Thread(target=self._run, args=(self._ending, previous), name="orsi-web", daemon=True)
                    self._thread.start()
            else:
                self._stop()

    def _stop(self):
        self.state = "off"
        if self._ending is not None:
            self._ending.set()
        if self._server is not None:
            self._server.should_exit = True

    def _bind(self, ending):
        # A connection that just closed can hold the port for a moment.
        for _ in range(20):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind(("127.0.0.1", self.port))
                return listener
            except OSError:
                listener.close()
                if ending.wait(0.25):
                    return None
        return None

    def _run(self, ending, previous):
        try:
            if previous is not None:
                previous.join(30)
            listener = self._bind(ending)
            if listener is None:
                with self._lock:
                    if self._ending is ending and not ending.is_set():
                        self.state = "port"
                return
            with listener:
                import anyio
                import uvicorn
                from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
                anyio.run(anyio.sleep, 0)  # Loads its event loop support now, not during the first sign-in.
                self.addresses.look()
                server = uvicorn.Server(uvicorn.Config(
                    build(self._host, self.access, self.addresses), loop="asyncio", http="h11", ws=WebSocketsSansIOProtocol,
                    ws_max_size=MAX_FRAME, ws_ping_interval=10, ws_ping_timeout=10, ws_per_message_deflate=False,
                    lifespan="off",
                    log_config=None, log_level="critical", access_log=False, proxy_headers=False, server_header=False,
                    limit_concurrency=100, timeout_keep_alive=30, timeout_graceful_shutdown=2))
                with self._lock:
                    if ending.is_set():
                        return
                    self._server, self.state = server, "on"
                server.run(sockets=[listener])
        except Exception as error:
            log.warning("Phone access stopped (%s).", type(error).__name__)
        finally:
            with self._lock:
                if self._ending is ending:
                    self._server = None
                    if self.state in ("on", "starting"):
                        self.state = "off"

    def stop(self):
        with self._lock:
            self._closed = True
            self._stop()
        self.access.close()

    def drain(self):
        if self._thread is not None:
            self._thread.join(15)
            if self._thread.is_alive():
                raise RuntimeError("Phone access is still stopping.")
