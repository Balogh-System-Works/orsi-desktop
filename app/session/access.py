"""Who may use the Desktop from a browser: one web password and its signed-in browsers.

The web password is separate from the profile password. Only a salted Argon2id value is
saved. Signed-in browsers live in memory, so a lock, a quit or a new password ends them all.
"""
from collections import OrderedDict, deque
from hashlib import sha256
from hmac import compare_digest
import logging
import secrets
from threading import Lock, RLock
from time import monotonic

from app.session.events import SessionError
from app.vault.crypto import b64, derive, kdf_spec, unb64
from app.vault.types import KdfCost, VaultError

log = logging.getLogger(__name__)
MIN_PASSWORD, MAX_PASSWORD = 12, 256
IDLE_SECONDS, MAX_SECONDS = 24 * 3600, 7 * 24 * 3600
MAX_SIGNED_IN = 20
_COST = KdfCost(3, 64 * 1024 * 1024)
_FREE_FAILURES, _FIRST_WAIT, _LONGEST_WAIT = 5, 15, 900
_TOTAL_FAILURES, _TOTAL_SECONDS = 50, 900
_MAX_CLIENTS = 1000


class SignInWait(SessionError):
    def __init__(self, seconds):
        super().__init__("wait", "Too many attempts. Wait before trying again.")
        self.seconds = max(1, int(seconds))


class WebAccess:
    def __init__(self, store=None, *, clock=monotonic):
        self._store, self._clock = store, clock
        self._lock, self._deriving = RLock(), Lock()
        self._signed_in = OrderedDict()
        self._failures = OrderedDict()
        self._recent = deque()
        self._listeners = set()
        self._closed = self.load_error = False
        self.enabled, self._password = False, None
        try:
            saved = store.load() if store is not None else None
        except (OSError, ValueError):
            saved = False
        if saved is None:
            return
        try:
            if (set(saved) != {"version", "enabled", "password"} or type(saved["version"]) is not int
                    or saved["version"] != 1 or type(saved["enabled"]) is not bool):
                raise ValueError
            if saved["password"] is not None:
                if set(saved["password"]) != {"kdf", "verifier"}:
                    raise ValueError
                unb64(saved["password"]["verifier"], 32)
            elif saved["enabled"]:
                raise ValueError
        except (ValueError, TypeError, AttributeError, KeyError, VaultError):
            self.load_error = True  # Unreadable choices keep access off and are left as they are.
            return
        self.enabled, self._password = saved["enabled"], saved["password"]

    @property
    def has_password(self):
        return self._password is not None

    @property
    def signed_in(self):
        with self._lock:
            return sum(self._current(key) for key in list(self._signed_in))

    def select(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("Phone access must be on or off.")
        with self._lock:
            if enabled and not self.has_password:
                raise ValueError("Set a web password first.")
            self._save(enabled, self._password)
        if not enabled:
            self.sign_out_all()

    def set_password(self, value):
        """Replace the web password. Every browser has to sign in again."""
        if not isinstance(value, str) or not MIN_PASSWORD <= len(value) <= MAX_PASSWORD:
            raise ValueError(f"Use between {MIN_PASSWORD} and {MAX_PASSWORD} characters.")
        spec = kdf_spec(_COST)
        verifier = b64(derive(value.encode(), spec))
        with self._lock:
            self._save(self.enabled, {"kdf": spec, "verifier": verifier})
        self.sign_out_all()

    def _save(self, enabled, password):
        if self._closed:
            raise RuntimeError("Phone access is closed.")
        if self.load_error:
            raise ValueError("The existing phone access settings were preserved.")
        if self._store is not None:
            self._store.save({"version": 1, "enabled": enabled, "password": password})
        self.enabled, self._password = enabled, password

    def sign_in(self, value, client):
        """Return a new session token, or refuse without saying why."""
        with self._lock:
            password = self._password
            if self._closed or not self.enabled or password is None:
                raise SessionError("refused", "Sign-in failed.")
            self._admit(client)  # Counted before the check, so parallel guesses all count.
        correct = False
        if isinstance(value, str) and 0 < len(value) <= MAX_PASSWORD:
            if not self._deriving.acquire(timeout=5):
                raise SignInWait(5)
            try:
                correct = compare_digest(derive(value.encode("utf-8", "replace"), password["kdf"]),
                                         unb64(password["verifier"], 32))
            except VaultError:
                log.warning("The saved web password could not be checked.")
            finally:
                self._deriving.release()
        with self._lock:
            # The password can change or access can end while this one was being checked.
            if not correct or self._closed or not self.enabled or self._password is not password:
                raise SessionError("refused", "Sign-in failed.")
            self._failures.pop(client, None)
            if self._recent:
                self._recent.pop()
            token, now = secrets.token_urlsafe(32), self._clock()
            self._signed_in[self._key(token)] = [now, now]
            while len(self._signed_in) > MAX_SIGNED_IN:
                self._signed_in.popitem(last=False)
        self._notify()
        return token

    def _admit(self, client):
        now = self._clock()
        while self._recent and now - self._recent[0] > _TOTAL_SECONDS:
            self._recent.popleft()
        if len(self._recent) >= _TOTAL_FAILURES:
            raise SignInWait(_TOTAL_SECONDS - (now - self._recent[0]))
        count, last = self._failures.get(client, (0, now))
        if count >= _FREE_FAILURES:
            wait = min(_LONGEST_WAIT, _FIRST_WAIT * 2 ** min(count - _FREE_FAILURES, 10)) - (now - last)
            if wait > 0:
                raise SignInWait(wait)
        self._failures[client] = count + 1, now
        self._failures.move_to_end(client)
        while len(self._failures) > _MAX_CLIENTS:
            self._failures.popitem(last=False)
        self._recent.append(now)

    @staticmethod
    def _key(token):
        return sha256(token.encode("utf-8", "replace")).digest()

    def _current(self, key):
        used = self._signed_in.get(key)
        if used is None:
            return False
        now = self._clock()
        if now - used[0] >= MAX_SECONDS or now - used[1] >= IDLE_SECONDS:
            del self._signed_in[key]
            return False
        return True

    def valid(self, token, *, used=True):
        """Whether this browser is signed in. A stream only looks, so it can't keep itself signed in."""
        if not isinstance(token, str) or not token:
            return False
        with self._lock:
            key = self._key(token)
            if self._closed or not self.enabled or not self._current(key):
                return False
            if used:
                self._signed_in[key][1] = self._clock()
            return True

    def sign_out(self, token):
        with self._lock:
            self._signed_in.pop(self._key(token), None)
        self._notify()

    def sign_out_all(self):
        with self._lock:
            self._signed_in.clear()
        self._notify()

    def listen(self, listener):
        """Call listener after any sign-out, so open streams end at once."""
        with self._lock:
            self._listeners.add(listener)

    def unlisten(self, listener):
        with self._lock:
            self._listeners.discard(listener)

    def _notify(self):
        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            listener()

    def close(self):
        with self._lock:
            self._closed, self.enabled, self._password = True, False, None
            self._failures.clear()
        self.sign_out_all()
