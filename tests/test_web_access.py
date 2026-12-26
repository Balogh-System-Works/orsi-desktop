"""Phone access over real loopback connections. Synthetic password and data, no provider, no Tailscale."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import socket
from time import monotonic

import pytest

import app.session.server as server
from app.session.access import IDLE_SECONDS, MAX_SECONDS, MAX_SIGNED_IN, SignInWait, WebAccess
from app.session.events import SessionError
from app.state.storage import JsonStore
from tests.test_threads import desktop, send
from tests.test_workstation import until

PASSWORD = "synthetic web password"
NAME = "workstation.example-tailnet.ts.net"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def access_with(tmp_path=None, clock=None):
    access = WebAccess(JsonStore(tmp_path / "web.json") if tmp_path else None, **({"clock": clock} if clock else {}))
    access.set_password(PASSWORD)
    access.select(True)
    return access


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def port(monkeypatch):
    value = free_port()
    monkeypatch.setattr(server, "PORT", value)
    monkeypatch.setattr(server, "tailnet_name", lambda: NAME)
    return value


class Browser:
    """One browser on this computer, or on the private network when through is set."""
    def __init__(self, port, *, through=False):
        self.port, self.cookie = port, None
        self.host = NAME if through else f"localhost:{port}"
        self.origin = f"https://{NAME}" if through else f"http://{self.host}"
        self.extra = {"Tailscale-User-Login": "person@example.com", "X-Forwarded-For": "100.64.0.9",
                      "X-Forwarded-Proto": "https"} if through else {}

    def open(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=20)
        values = {"Host": self.host, **self.extra}
        if method == "POST":
            values |= {"Origin": self.origin, "Content-Type": "application/json"}
        if self.cookie:
            values["Cookie"] = self.cookie
        values |= headers or {}
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        connection.request(method, path, data, {key: value for key, value in values.items() if value is not None})
        return connection, connection.getresponse()

    def ask(self, method, path, body=None, headers=None):
        """Status and JSON, while the application thread keeps running."""
        def request():
            connection, response = self.open(method, path, body, headers)
            try:
                raw = response.read()
                self.response = response
                return response.status, json.loads(raw) if "json" in response.headers.get("Content-Type", "") else raw
            finally:
                connection.close()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(request)
            until(future.done, 25)
            return future.result()

    def sign_in(self, password=PASSWORD):
        status, result = self.ask("POST", "/api/sign-in", {"password": password})
        if status == 200:
            self.cookie = self.response.headers["Set-Cookie"].split(";")[0]
        return status, result


class Stream:
    """Reads server-sent events on its own thread."""
    def __init__(self, browser, cursor, **headers):
        self.events, self.ended = [], False
        self._pool = ThreadPoolExecutor(1)
        self._future = self._pool.submit(self._read, browser, cursor, headers)

    def _read(self, browser, cursor, headers):
        connection, response = browser.open("GET", "/api/events?cursor=" + cursor, headers=headers)
        self.status, fields = response.status, {}
        for line in response:
            line = line.decode().rstrip("\n")
            if line and not line.startswith(":"):
                key, _, value = line.partition(": ")
                fields[key] = value
            elif fields:
                self.events.append((fields["event"], json.loads(fields["data"]), fields.get("id")))
                fields = {}
        connection.close()
        self.ended = True

    def kinds(self):
        return [kind for kind, _, _ in self.events]

    def close(self):
        self._pool.shutdown()


@contextmanager
def served(tmp_path, port, **options):
    with desktop(tmp_path, **options) as owner:
        web = owner.threads.web
        web.access.set_password(PASSWORD)
        web.access.select(True)
        web.apply()
        until(lambda: web.state == "on", 20)
        until(lambda: connects(port), 10)
        yield owner, web


def connects(port):
    with socket.socket() as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


# The password and signed-in browsers.

def test_password_is_saved_only_as_a_verifier_and_choices_survive(tmp_path):
    access = access_with(tmp_path)
    saved = (tmp_path / "web.json").read_text()
    assert PASSWORD not in saved and json.loads(saved)["password"]["kdf"]["name"] == "argon2id13"
    again = WebAccess(JsonStore(tmp_path / "web.json"))
    assert again.enabled and again.has_password and again.valid(again.sign_in(PASSWORD, "a"))
    token = access.sign_in(PASSWORD, "a")
    assert not again.valid(token)  # A signed-in browser belongs to one unlock.
    assert token not in str(access._signed_in)


def test_access_is_off_until_a_password_is_set(tmp_path):
    access = WebAccess(JsonStore(tmp_path / "web.json"))
    assert not access.enabled and not access.has_password
    with pytest.raises(ValueError):
        access.select(True)
    for value in ("short", "x" * 257, None, 5):
        with pytest.raises(ValueError):
            access.set_password(value)
    with pytest.raises(SessionError):
        access.sign_in("", "a")


@pytest.mark.parametrize("damage", ["{", "[]", '{"version": 2, "enabled": true, "password": null}',
                                    '{"version": 1, "enabled": true, "password": null}',
                                    '{"version": 1, "enabled": true, "password": {"kdf": {}, "verifier": "x"}}'])
def test_damaged_settings_keep_access_off_and_are_preserved(tmp_path, damage):
    path = tmp_path / "web.json"
    path.write_text(damage)
    access = WebAccess(JsonStore(path))
    assert access.load_error and not access.enabled
    with pytest.raises(ValueError):
        access.set_password(PASSWORD)
    assert path.read_text() == damage


def test_guessing_is_slowed_per_client_and_in_total():
    clock = Clock()
    access = access_with(clock=clock)
    for _ in range(5):
        with pytest.raises(SessionError) as error:
            access.sign_in("wrong password!", "a")
        assert error.value.code == "refused"
    with pytest.raises(SignInWait) as error:
        access.sign_in(PASSWORD, "a")  # Even the right password waits.
    assert 0 < error.value.seconds <= 15
    assert access.valid(access.sign_in(PASSWORD, "b"))  # Someone else isn't locked out.
    clock.now += 15
    with pytest.raises(SessionError) as error:
        access.sign_in("wrong password!", "a")
    assert error.value.code == "refused"
    clock.now += 15
    with pytest.raises(SignInWait):  # The wait doubles.
        access.sign_in(PASSWORD, "a")
    clock.now += 15
    assert access.valid(access.sign_in(PASSWORD, "a"))
    for number in range(server_total() - len(access._recent)):
        access._admit(f"client {number}")
    with pytest.raises(SignInWait):
        access.sign_in(PASSWORD, "new client")
    clock.now += 901
    assert access.valid(access.sign_in(PASSWORD, "new client"))


def server_total():
    from app.session import access
    return access._TOTAL_FAILURES


def test_parallel_guesses_all_count():
    access = access_with()

    def guess(_):
        try:
            access.sign_in("wrong password!", "a")
        except SessionError as error:
            return error.code
    with ThreadPoolExecutor(12) as pool:
        codes = list(pool.map(guess, range(12)))
    assert codes.count("refused") == 5 and codes.count("wait") == 7


def test_browsers_expire_even_while_a_stream_stays_open():
    clock = Clock()
    access = access_with(clock=clock)
    token = access.sign_in(PASSWORD, "a")
    clock.now += IDLE_SECONDS - 1
    assert access.valid(token, used=False)
    clock.now += 1
    assert not access.valid(token)
    token = access.sign_in(PASSWORD, "a")
    for _ in range(int(MAX_SECONDS // 3600) - 1):
        clock.now += 3600
        assert access.valid(token)
    clock.now += 3600
    assert not access.valid(token)


def test_a_new_password_turning_off_and_closing_sign_everyone_out():
    access = access_with()
    token = access.sign_in(PASSWORD, "a")
    access.set_password("another web password")
    assert not access.valid(token) and access.signed_in == 0
    token = access.sign_in("another web password", "a")
    access.sign_out_all()
    assert not access.valid(token) and access.signed_in == 0
    token = access.sign_in("another web password", "a")
    access.select(False)
    assert not access.valid(token)
    access.select(True)
    assert not access.valid(token)
    tokens = [access.sign_in("another web password", "a") for _ in range(MAX_SIGNED_IN + 1)]
    assert not access.valid(tokens[0]) and all(map(access.valid, tokens[1:]))
    access.close()
    assert not any(map(access.valid, tokens))


# The server.

def test_nothing_listens_until_it_is_turned_on(tmp_path, port):
    with desktop(tmp_path) as owner:
        web = owner.threads.web
        assert web.state == "off" and not connects(port)
        web.access.set_password(PASSWORD)
        web.apply()
        assert web.state == "off" and not connects(port)
        web.access.select(True)
        web.apply()
        until(lambda: web.state == "on" and connects(port), 20)
        with socket.socket() as probe:  # Nobody else can take over the same address.
            with pytest.raises(OSError):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", port))
        for address in {item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}:
            if not address.startswith("127."):
                with socket.socket() as probe:
                    probe.settimeout(0.5)
                    assert probe.connect_ex((address, port)) != 0
        web.access.select(False)
        web.apply()
        until(lambda: not connects(port), 10)
        web.access.select(True)
        web.apply()
        until(lambda: web.state == "on" and connects(port), 20)


def test_every_operation_needs_a_signed_in_browser(tmp_path, port):
    with served(tmp_path, port) as (owner, web):
        browser = Browser(port)
        view = send(owner, "A private question")
        paths = [("GET", "/api/snapshot", None), ("GET", "/api/events?cursor=x", None),
                 ("GET", "/api/threads/x/messages", None), ("POST", "/api/messages", {}), ("POST", "/api/sign-out", {}),
                 ("POST", "/api/threads/x/cancel", {}), ("POST", "/api/threads/x/decision", {})]
        for cookie in (None, server.COOKIE + "=", server.COOKIE + "=" + "a" * 43):
            browser.cookie = cookie
            for method, path, body in paths:
                assert browser.ask(method, path, body) == (401, {"error": "refused", "message": "Sign in first."})
        browser.cookie = None
        assert browser.sign_in("not the web password")[0] == 401 and "Set-Cookie" not in browser.response.headers
        for path in ("/", "/app.js", "/app.css"):
            status, page = browser.ask("GET", path)
            assert status == 200 and b"private question" not in page
            assert "default-src 'none'" in browser.response.headers["Content-Security-Policy"]
            assert browser.response.headers["Cache-Control"] == "no-store"
        assert browser.sign_in()[0] == 200
        sent = browser.response.headers["Set-Cookie"]
        assert all(part in sent for part in ("HttpOnly", "Secure", "SameSite=strict", "Path=/")) and "Domain" not in sent
        status, snapshot = browser.ask("GET", "/api/snapshot")
        assert status == 200 and snapshot["threads"][0]["run"]["run_id"] == view.runtime.turn.run_id
        assert snapshot["settings"] == {"review_required": True}
        for method, path in (("GET", "/api/nothing"), ("GET", "/../app/main.py"), ("GET", "/docs")):
            assert browser.ask(method, path)[0] == 404
        view.inference.local.release.set()
        until(lambda: view.runtime.turn is None)


def test_other_websites_and_addresses_are_refused(tmp_path, port):
    with served(tmp_path, port) as (owner, web):
        browser, phone = Browser(port), Browser(port, through=True)
        assert browser.sign_in()[0] == 200 and phone.sign_in()[0] == 200
        assert phone.ask("GET", "/api/snapshot")[0] == 200
        view = owner.window
        message = {"text": "Injected", "request_id": "request-one", "generation": owner.threads.session.events.generation}
        for headers in ({"Origin": "https://evil.example"}, {"Origin": None}, {"Origin": "null"},
                        {"Origin": f"https://{NAME}"}, {"Origin": f"http://localhost:{port + 1}"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
                        {"Host": "evil.example"}, {"Host": f"evil.example:{port}"}, {"Host": f"localhost:{port}.evil.example"}):
            assert browser.ask("POST", "/api/messages", message, headers)[0] == 403, headers
        for headers in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Tailscale-User-Login": "person@example.com"}, {"X-Forwarded-For": "100.64.0.9"}):
            assert browser.ask("GET", "/api/snapshot", headers=headers)[0] == 403, headers
        # Through Tailscale: only this computer's own name, and never from the public internet.
        for headers in ({"Host": "other.example-tailnet.ts.net"}, {"Tailscale-User-Login": None},
                        {"Tailscale-Funnel-Request": "?1"}, {"Host": f"localhost:{port}"}):
            assert phone.ask("GET", "/api/snapshot", headers=headers)[0] == 403, headers
            assert phone.ask("GET", "/", headers=headers)[0] == 403, headers
        linked = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        assert browser.ask("GET", "/", headers=linked)[0] == 200
        assert browser.ask("GET", "/api/snapshot", headers=linked)[0] == 403
        assert browser.ask("POST", "/api/messages", message, {"Content-Type": "text/plain"})[0] == 400
        assert view.runtime.turn is None and len(owner.threads.views) == 1


def test_malformed_requests_change_nothing(tmp_path, port):
    with served(tmp_path, port) as (owner, web):
        browser = Browser(port)
        browser.sign_in()
        generation = owner.threads.session.events.generation
        good = {"text": "Hello", "request_id": "request-one", "generation": generation}
        for body in (b"", b"{", b"[]", b"\xff\xfe", b"[" * 100_000, {}, {**good, "extra": 1}, {"text": "Hello"},
                     {**good, "text": 5}, {**good, "text": " "}, {**good, "request_id": None},
                     json.dumps(good).encode() + b" " * server.MAX_BODY):  # Valid, but too large.
            assert browser.ask("POST", "/api/messages", body)[0] == 400, str(body)[:40]
        assert browser.ask("POST", "/api/messages", {**good, "generation": "old"}) == (
            409, {"error": "stale", "message": "O.R.S.I. was restarted or unlocked again. Take a new snapshot."})
        for value in ([], {"a": 1}):
            assert browser.ask("POST", "/api/messages", {**good, "thread_id": value})[0] in (400, 404, 503)
        assert browser.ask("GET", "/api/threads/%2e%2e%2fsecret/messages")[0] == 404
        assert len(owner.threads.views) == 1 and owner.window.runtime.turn is None
        assert browser.ask("GET", "/api/snapshot")[1]["threads"] == []


def test_phone_starts_follows_rejoins_and_reads_history(tmp_path, port):
    with served(tmp_path, port) as (owner, web):
        phone = Browser(port, through=True)
        phone.sign_in()
        snapshot = phone.ask("GET", "/api/snapshot")[1]
        stream = Stream(phone, snapshot["cursor"])
        message = {"text": "Plan the release", "request_id": "request-one", "generation": snapshot["generation"]}
        status, started = phone.ask("POST", "/api/messages", message)
        assert status == 200 and phone.ask("POST", "/api/messages", message)[1]["repeated"]
        view = owner.threads._live()[started["thread_id"]]
        until(lambda: "text" in stream.kinds())
        texts = [data for kind, data, _ in stream.events if kind == "text"]
        assert texts[0]["run_id"] == started["run_id"] and texts[0]["replace"].startswith("Reviewing")
        # Rejoin from the middle: the rest arrives once, in order.
        middle = next(identity for kind, _, identity in stream.events if kind == "thread")
        view.inference.local.observer(view.runtime.partial_text + " Nearly there.")
        until(lambda: any(data.get("append") == " Nearly there." for _, data, _ in stream.events))
        rejoined = Stream(phone, "ignored", **{"Last-Event-ID": middle})
        until(lambda: any(data.get("append") == " Nearly there." for _, data, _ in rejoined.events))
        position = [identity for _, _, identity in stream.events].index(middle)
        assert rejoined.events == stream.events[position + 1:]
        assert len(view.inference.local.inputs) == 1
        view.inference.local.release.set()
        until(lambda: started["thread_id"] not in owner.threads._live())
        until(lambda: stream.events[-1][1].get("state") == "Completed")
        numbers = [int(identity.split(".")[1]) for _, _, identity in stream.events]
        assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
        history = phone.ask("GET", f"/api/threads/{started['thread_id']}/messages")[1]["messages"]
        assert [item["content"] for item in history] == ["Plan the release", "Draft 2 is ready."]
        assert phone.ask("GET", "/api/events?cursor=old.1")[0] == 409
        web.access.sign_out_all()
        for item in (stream, rejoined):
            until(lambda: item.ended, 10)
            item.close()


def test_phone_approves_the_exact_operation(tmp_path, port):
    with served(tmp_path, port, tools=True) as (owner, web):
        target = owner.manager.application_root.parent / "notes-1.txt"
        view = send(owner, f'Write text to "{target}":\nDraft 1')
        until(lambda: view.runtime.pending_approval)
        phone = Browser(port, through=True)
        phone.sign_in()
        thread = phone.ask("GET", "/api/snapshot")[1]["threads"][0]
        path = f"/api/threads/{thread['thread_id']}/decision"
        review = {"run_id": thread["run"]["run_id"], "approval_id": thread["approval"]["approval_id"], "approved": True}
        assert phone.ask("POST", path, {**review, "approval_id": "0" * 32})[1]["error"] == "stale"
        assert phone.ask("POST", path, {**review, "approved": "yes"})[0] == 400
        assert not target.exists()
        assert phone.ask("POST", path, review)[0] == 200
        assert phone.ask("POST", path, review)[0] == 409
        until(lambda: view.runtime.turn is None)
        assert target.read_bytes() == b"Draft 1\n"


def test_signing_out_ends_only_that_browser_and_its_streams(tmp_path, port):
    with served(tmp_path, port) as (owner, web):
        one, two = Browser(port), Browser(port, through=True)
        one.sign_in()
        two.sign_in()
        cursor = one.ask("GET", "/api/snapshot")[1]["cursor"]
        streams = [Stream(one, cursor), Stream(two, cursor)]
        until(lambda: len(web.access._listeners) == 2)
        assert web.access.signed_in == 2
        old = one.cookie
        assert one.ask("POST", "/api/sign-out", {})[0] == 200 and "Max-Age=0" in one.response.headers["Set-Cookie"]
        until(lambda: streams[0].ended, 5)
        assert streams[0].kinds() == ["signed_out"] and not streams[1].ended
        one.cookie = old  # A copied cookie is worthless after signing out.
        assert one.ask("GET", "/api/snapshot")[0] == 401 and two.ask("GET", "/api/snapshot")[0] == 200
        web.access.set_password("another web password")
        until(lambda: streams[1].ended, 5)
        assert two.ask("GET", "/api/snapshot")[0] == 401 and two.sign_in()[0] == 401
        for item in streams:
            item.close()
        until(lambda: not web.access._listeners and not owner.threads.session.events._listeners)


def test_locking_the_profile_closes_the_server_and_a_new_unlock_needs_a_new_sign_in(tmp_path, port):
    with served(tmp_path, port, encrypted=True) as (owner, web):
        phone = Browser(port, through=True)
        phone.sign_in()
        stream = Stream(phone, phone.ask("GET", "/api/snapshot")[1]["cursor"])
        until(lambda: web.access._listeners)
        begun = monotonic()
        owner.transition(owner.manager.lock)
        assert monotonic() - begun < 10
        until(lambda: stream.ended and not connects(port), 10)
        stream.close()
        assert not web.access.has_password and not web._thread.is_alive()
        from pathlib import Path
        assert not any(b"argon2id13" in path.read_bytes() and b"verifier" in path.read_bytes()
                       for path in Path(tmp_path / "first").rglob("*") if path.is_file())
        owner.transition(lambda: owner.manager.select(tmp_path / "first", encrypted=True,
                                                      password=b"synthetic test password 2027!"))
        again = owner.threads.web
        assert again is not web
        until(lambda: again.state == "on" and connects(port), 20)
        assert phone.ask("GET", "/api/snapshot")[0] == 401
        assert phone.sign_in()[0] == 200 and phone.ask("GET", "/api/snapshot")[0] == 200


def test_a_taken_port_is_reported(tmp_path, port, monkeypatch):
    with socket.socket() as other, desktop(tmp_path) as owner:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        other.bind(("127.0.0.1", port))
        other.listen()
        web = owner.threads.web
        web.access.set_password(PASSWORD)
        web.access.select(True)
        web.apply()
        until(lambda: web.state == "port", 20)
        controls = owner.window.settings_panel.web_controls
        controls.sync()
        assert str(port) in controls.feedback.text()


def test_settings_turn_access_on_and_sign_out(tmp_path, port):
    with desktop(tmp_path) as owner:
        view, web = owner.window, owner.threads.web
        view.settings_button.click()
        controls = view.settings_panel.web_controls
        until(controls.isVisible)
        assert not controls.toggle.isChecked() and not controls.toggle.isEnabled()
        controls.password.setText("short")
        controls.save.click()
        assert not web.access.has_password and "12" in controls.feedback.text() and not controls.password.text()
        controls.password.setText(PASSWORD)
        controls.save.click()
        assert web.access.has_password and not controls.password.text() and controls.toggle.isEnabled()
        assert not web.access.enabled and not connects(port)
        controls.toggle.click()
        until(lambda: web.state == "on" and connects(port), 20)
        controls.sync()
        assert NAME in controls.feedback.text() and controls.toggle.isChecked()
        browser = Browser(port)
        browser.sign_in()
        controls.sync()
        assert controls.sign_out.isEnabled() and "1" in controls.sign_out.text()
        controls.sign_out.click()
        assert browser.ask("GET", "/api/snapshot")[0] == 401
        controls.toggle.click()
        until(lambda: not connects(port), 10)
        assert not web.access.enabled


def test_only_this_computers_tailnet_name_is_accepted(monkeypatch):
    import subprocess
    from types import SimpleNamespace
    monkeypatch.setattr(server.Path, "is_file", lambda self: True)
    for output, expected in ((b'{"Self": {"DNSName": "PC.example-tailnet.ts.net."}}', "pc.example-tailnet.ts.net"),
                             (b'{"Self": {"DNSName": "evil.example."}}', None), (b'{"Self": {"DNSName": ""}}', None),
                             (b"{}", None), (b"", None), (b'{"Self": {"DNSName": "a.ts.net/evil"}}', None)):
        monkeypatch.setattr(subprocess, "run", lambda *a, output=output, **k: SimpleNamespace(stdout=output))
        assert server.tailnet_name() == expected
