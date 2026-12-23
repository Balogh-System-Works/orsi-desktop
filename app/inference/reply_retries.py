"""One retry allowance per reply, including the agent's optional reconnect."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from random import uniform
from time import time


_CURRENT = ContextVar("orsi_reply_attempts", default=None)


@dataclass
class ReplyAttempts:
    sent: int = 0
    max_retries: int = 5

    @property
    def can_retry(self):
        # The original send doesn't consume a retry.
        return self.sent <= self.max_retries

    @contextmanager
    def bind(self):
        # ProviderTurn copies the context to its worker. Concurrent turns never
        # share this counter, even when they share an account's rate pacer.
        token = _CURRENT.set(self)
        try:
            yield
        finally:
            _CURRENT.reset(token)


def reply_attempts(max_retries):
    attempts = _CURRENT.get() or ReplyAttempts()
    attempts.max_retries = max_retries
    return attempts


def retry_delay(number, headers):
    """Apply jitter to exponential backoff and respect provider wait hints."""
    for key, scale in (("retry-after-ms", 0.001), ("retry-after", 1)):
        value = headers.get(key)
        if not value:
            continue
        try:
            delay = float(value) * scale
        except ValueError:
            if key != "retry-after":
                continue
            try:
                delay = parsedate_to_datetime(value).timestamp() - time()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
        # The enclosing request deadline also bounds long provider waits.
        if 0 < delay < float("inf"):
            return delay + uniform(0, min(0.5, delay * 0.25))
    return uniform(0.75, 1.0) * 0.5 * 2 ** (number - 1)
