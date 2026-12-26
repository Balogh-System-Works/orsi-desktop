"""What the user adds while a request is being worked on.

One inbox belongs to one run. The run takes from it only between steps, when every tool
result is in. Whatever it has not sent to the model when it ends is reported as not
delivered, never carried into another run.
"""
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.runtime.activity import report_activity

MAX_TEXT = 4000
MAX_WAITING = 10
WAITING, DELIVERED, UNDELIVERED = "waiting", "delivered", "undelivered"
NOTICE = ("The user sent the next message while you were working. Follow it together with the original request. "
          "Where they differ, the newer message applies. Keep finished work and continue from here.")


class GuidanceRefused(RuntimeError):
    """Nothing was accepted. The code is stable, the message may be shown."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Guidance(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)
    guidance_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    after_calls: int = Field(default=0, ge=0)  # Settled calls of the turn before it was read.


def checked_text(text):
    """The text to deliver, or a refusal that the user can act on."""
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise GuidanceRefused("invalid", "Enter a message first.")
    if len(text) > MAX_TEXT:
        raise GuidanceRefused("invalid", f"Keep it under {MAX_TEXT:,} characters while O.R.S.I. is working.")
    if text.startswith("/"):
        raise GuidanceRefused("invalid", "Commands work after O.R.S.I. finishes.")
    return text


class GuidanceInbox:
    """Safe to use from any thread. The observer gets each message with its new state."""
    def __init__(self, observer=None):
        self._observer = observer
        self._lock = Lock()
        self._waiting = []
        self._closed = False
        self.delivered = ()

    def _report(self, items, state):
        for item in items:
            report_activity(self._observer, (item, state))

    def add(self, text, guidance_id=None):
        item = Guidance(guidance_id=guidance_id or uuid4().hex, text=text)
        with self._lock:
            if self._closed:
                raise GuidanceRefused("stale", "O.R.S.I. is already finishing this reply. Send it when it's done.")
            if len(self._waiting) >= MAX_WAITING:
                raise GuidanceRefused("busy", "Wait until O.R.S.I. reads what you already sent.")
            self._waiting.append(item)
        self._report((item,), WAITING)
        return item

    def waiting(self):
        """What the next model request should include. It still counts as waiting until sent()."""
        with self._lock:
            return tuple(self._waiting)

    def sent(self, items):
        """These are part of a model request that is starting now."""
        with self._lock:
            waiting = {item.guidance_id for item in self._waiting}
            items = tuple(item for item in items if item.guidance_id in waiting)
            read = {item.guidance_id for item in items}
            self._waiting = [item for item in self._waiting if item.guidance_id not in read]
            self.delivered += items
        self._report(items, DELIVERED)

    def restore(self, items):
        """Messages that this run already read before O.R.S.I. restarted."""
        with self._lock:
            self.delivered = tuple(items)
        self._report(items, DELIVERED)

    def close(self):
        """Accept nothing more. What is still waiting was not delivered."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            missed, self._waiting = tuple(self._waiting), []
        self._report(missed, UNDELIVERED)
