"""An ordered, bounded record of what changed, for clients that join or rejoin.

Readers hold only a cursor. One that falls behind is told to take a new snapshot,
so it can never delay the app or another reader. Nothing is written to disk.
"""
from collections import deque
import json
from threading import Condition
from typing import NamedTuple
from uuid import uuid4

MAX_EVENTS = 4000
MAX_CHARS = 4_000_000


class SessionError(RuntimeError):
    """A refused operation. The code is stable, the message may be shown."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Event(NamedTuple):
    cursor: str
    kind: str
    data: dict


class EventLog:
    def __init__(self, *, max_events=MAX_EVENTS, max_chars=MAX_CHARS):
        # A new unlock or restart is a new generation, so old cursors can't be mistaken for current ones.
        self.generation = uuid4().hex
        self._limits = max_events, max_chars
        self._events = deque()
        self._last = self._size = 0
        self._changed = Condition()
        self._closed = False
        self._listeners = set()

    def listen(self, listener):
        """Call listener after every change, from the thread that made it."""
        with self._changed:
            self._listeners.add(listener)

    def unlisten(self, listener):
        with self._changed:
            self._listeners.discard(listener)

    def _notify(self):
        with self._changed:
            listeners = tuple(self._listeners)
        for listener in listeners:
            listener()

    @property
    def cursor(self):
        with self._changed:
            return f"{self.generation}.{self._last}"

    def publish(self, kind, data):
        size = len(json.dumps(data, ensure_ascii=False))
        with self._changed:
            if self._closed:
                return
            self._last += 1
            self._events.append((Event(f"{self.generation}.{self._last}", kind, data), size))
            self._size += size
            while len(self._events) > self._limits[0] or self._size > self._limits[1]:
                self._size -= self._events.popleft()[1]
            self._changed.notify_all()
        self._notify()

    def read(self, cursor, *, timeout=0.0, limit=200):
        """Events after a cursor, waiting up to timeout for the first one."""
        generation, _, number = cursor.partition(".") if isinstance(cursor, str) else ("", "", "")
        with self._changed:
            if self._closed:
                raise SessionError("closed", "The profile is locked or O.R.S.I. is closing.")
            if (generation != self.generation or not (number.isascii() and number.isdigit()) or len(number) > 18
                    or int(number) > self._last):
                raise SessionError("gap", "Take a new snapshot.")
            position = int(number)
            self._changed.wait_for(lambda: self._closed or self._last > position, timeout)
            if self._closed:
                raise SessionError("closed", "The profile is locked or O.R.S.I. is closing.")
            first = self._last - len(self._events)
            if position < first:
                raise SessionError("gap", "Take a new snapshot.")
            return tuple(event for event, _ in list(self._events)[position - first:position - first + limit])

    def close(self):
        with self._changed:
            self._closed = True
            self._events.clear()
            self._size = 0
            self._changed.notify_all()
        self._notify()
