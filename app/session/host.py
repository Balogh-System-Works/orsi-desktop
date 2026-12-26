"""The same thread operations the window uses, callable from any other thread.

Every change runs on the application thread through the existing runtimes, so there
is one owner of runs, approvals and settings. Nothing here listens on a network.
"""
from collections import OrderedDict
from concurrent.futures import CancelledError, Future
import logging
from threading import Lock
from time import monotonic, time

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from app.conversation.guidance import GuidanceRefused
from app.conversation.titles import navigation_title
from app.session.events import EventLog, SessionError

log = logging.getLogger(__name__)
CALL_SECONDS = 10
MAX_TEXT = 100_000
_REMEMBERED_REQUESTS = 1000


class SessionHost(QObject):
    """One per unlocked profile, created and closed together with its threads."""
    _requested = Signal(object)

    def __init__(self, threads):
        super().__init__(threads)
        self._threads = threads
        self.events = EventLog()
        self._rows = {}
        self._settings = None
        self._texts = {}
        self._expiry = {}
        self._started = OrderedDict()
        self._guidance = {}
        self._waiting = set()
        self._lock = Lock()
        self._closed = False
        self._requested.connect(self._perform, Qt.ConnectionType.QueuedConnection)

    # Observations, on the application thread.

    def attach(self, view):
        view.runtime.preview_changed.connect(lambda text: self._text(view, text))
        view.runtime.progress_changed.connect(lambda *_: self.sync())

    def _text(self, view, text):
        turn = view.runtime.turn
        if self._closed or turn is None or not text:
            return
        run, shown = self._texts.get(view, (None, ""))
        shown = shown if run == turn.run_id else ""
        if text == shown:
            return
        self._texts[view] = turn.run_id, text
        change = {"append": text[len(shown):]} if shown and text.startswith(shown) else {"replace": text}
        self.events.publish("text", {"thread_id": view.service.store.session_id, "run_id": turn.run_id, **change})

    def sync(self):
        """Publish every thread that differs from what clients last saw."""
        if self._closed:
            return
        rows = self._describe()
        settings = {"review_required": bool(self._threads.owner.window._tool_approval_required)}
        if settings != self._settings:
            self._settings = settings
            self.events.publish("settings", settings)
        for identity, row in rows.items():
            if self._rows.get(identity) != row:
                self.events.publish("thread", row)
        for identity in self._rows.keys() - rows.keys():
            self.events.publish("removed", {"thread_id": identity})
        self._rows = rows
        self._texts = {view: value for view, value in self._texts.items() if view.runtime.turn is not None}

    def _describe(self):
        from app.ui.threads import status
        threads, rows, reviews, guidance = self._threads, {}, {}, {}
        live = threads._live()
        for identity, record in threads.records.items():
            view = live.get(identity)
            turn = view.runtime.turn if view else None
            if record["empty"] and turn is None:
                continue  # Unsent drafts stay on the computer they were typed on.
            review = view.runtime.pending_approval if turn is not None else None
            if review is not None:
                # The deadline is monotonic. Convert it once, so an unchanged review stays unchanged.
                reviews[review.approval_id] = self._expiry.get(
                    review.approval_id, round(time() + review.expires_at - monotonic()))
            # Kept after the run and its view are gone, so a client that was away learns what was not read.
            guidance[identity] = ([{"guidance_id": item.guidance_id, "text": item.text, "state": state}
                                   for item, state in view.runtime.guidance.values()]
                                  if view and (turn or view.runtime.guidance) else self._guidance.get(identity, []))
            rows[identity] = {
                "thread_id": identity,
                "title": threads.names.get(identity) or navigation_title(record),
                "state": status(view, record["status"]),
                "directory": record["directory"],
                "activity_at": record["activity_at"],
                "mode": getattr(view.service.inference, "mode", None) if view else None,
                "model": view.composer_model_selector.currentText() if view else None,
                "run": None if turn is None else {
                    "run_id": turn.run_id, "task_id": turn.task_id,
                    "turn_id": getattr(view.service, "active_turn_id", None),
                    "phase": str(view.runtime.progress.phase), "stopping": view.runtime.cancelling,
                    "takes_guidance": view.runtime.takes_guidance},
                "guidance": guidance[identity],
                "approval": None if review is None else {
                    "approval_id": review.approval_id, "capability": review.capability, "resource": review.resource,
                    "preview": review.approval_preview, "expires_at": reviews[review.approval_id]},
            }
        self._expiry, self._guidance = reviews, guidance
        return rows

    # Operations, from any thread.

    def snapshot(self):
        """Everything a client needs to continue from the returned cursor."""
        def read():
            self.sync()
            texts = {view.service.store.session_id: text for view, (_, text) in self._texts.items()}
            return {"generation": self.events.generation, "cursor": self.events.cursor,
                    "settings": self._settings, "threads": [dict(row, partial_text=texts.get(identity, "")) for identity, row in self._rows.items()]}
        return self._call(read)

    def history(self, thread_id, *, cursor=None, limit=20):
        """Saved messages of one thread, a page at a time from the newest."""
        def find():
            view = self._threads._live().get(thread_id)
            if thread_id not in self._rows:
                raise SessionError("not_found", "This thread is unavailable.")
            return (view.service if view else self._threads.root).store
        store = self._call(find)
        try:
            page = store.read_session_page(thread_id, cursor=cursor, limit=limit)
        except Exception as error:
            log.warning("Thread history could not be read (%s).", type(error).__name__)
            raise SessionError("unavailable", "Reopen the thread to read its messages.") from error
        return {"thread_id": thread_id, "next_cursor": page["next_cursor"], "messages": [
            {"role": item.role, "content": item.content, "at": item.timestamp, "turn_id": item.turn_id,
             "stopped": item.stopped,
             "guidance": [{"text": added.text, "at": added.timestamp} for added in item.guidance]}
            for item in page["messages"]]}

    def start(self, text, *, request_id, generation, thread_id=None):
        """Send one message, or open a thread with it. Repeating a request_id never sends twice."""
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise SessionError("invalid", f"Send between 1 and {MAX_TEXT:,} characters.")
        self._check_request_id(request_id)
        return self._call(lambda: self._start(text.strip(), request_id, generation, thread_id))

    def guide(self, thread_id, run_id, text, *, request_id):
        """Add to exactly this run. Its state in the thread tells whether O.R.S.I. read it in time."""
        self._check_request_id(request_id)
        return self._call(lambda: self._guide(thread_id, run_id, text, request_id))

    def cancel(self, thread_id, run_id):
        """Stop exactly this run. A later run of the same thread is never affected."""
        def stop():
            self._running(thread_id, run_id).cancel_current_task()
            return {"thread_id": thread_id, "run_id": run_id, "stopping": True}
        return self._call(stop)

    def decide(self, thread_id, run_id, approval_id, approved):
        """Answer the exact operation under review. The first valid decision wins."""
        if type(approved) is not bool:
            raise SessionError("invalid", "Approval must be an explicit yes or no.")
        return self._call(lambda: self._decide(thread_id, run_id, approval_id, approved))

    # Changes, on the application thread.

    @staticmethod
    def _check_request_id(request_id):
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 128:
            raise SessionError("invalid", "A request needs its own ID.")

    def _repeated(self, request_id, asked):
        """The first result of a request that was already accepted."""
        if request_id not in self._started:
            return None
        before, result = self._started[request_id]
        if before != asked:
            raise SessionError("conflict", "This request ID was already used for something else.")
        return dict(result, repeated=True)

    def _accepted(self, request_id, asked, result):
        self._started[request_id] = asked, result
        while len(self._started) > _REMEMBERED_REQUESTS:
            self._started.popitem(last=False)
        return dict(result, repeated=False)

    def _guide(self, thread_id, run_id, text, request_id):
        asked = (thread_id, run_id, text)
        if repeated := self._repeated(request_id, asked):
            return repeated
        try:
            self._running(thread_id, run_id).runtime.guide(text, request_id)
        except GuidanceRefused as error:
            raise SessionError(error.code, str(error)) from None
        return self._accepted(request_id, asked,
                              {"thread_id": thread_id, "run_id": run_id, "guidance_id": request_id})

    def _start(self, text, request_id, generation, thread_id):
        if generation != self.events.generation:
            raise SessionError("stale", "O.R.S.I. was restarted or unlocked again. Take a new snapshot.")
        if repeated := self._repeated(request_id, (thread_id, text)):
            return repeated
        if thread_id is not None and thread_id not in self._rows:
            raise SessionError("not_found", "This thread is unavailable.")
        view = self._threads.start_from_client(thread_id, text)
        turn = view.runtime.turn
        result = {"thread_id": view.service.store.session_id, "run_id": turn.run_id, "task_id": turn.task_id}
        return self._accepted(request_id, (thread_id, text), result)

    def _running(self, thread_id, run_id):
        view = self._threads._live().get(thread_id)
        if view is None or view.runtime.turn is None or view.runtime.turn.run_id != run_id:
            raise SessionError("stale", "That run has already ended.")
        return view

    def _decide(self, thread_id, run_id, approval_id, approved):
        view = self._running(thread_id, run_id)
        review, panel = view.runtime.pending_approval, view._approval_panel
        if (review is None or panel is None or review.approval_id != approval_id
                or view.service.approval_status(approval_id) != "pending"):
            raise SessionError("stale", "That review was already answered or has expired.")
        panel.finish(approved)  # The same path as the desktop buttons, including the final expiry check.
        outcome = view.service.approval_status(approval_id)
        if outcome not in (("approved", "consumed") if approved else ("denied",)):
            raise SessionError("stale", "That review was already answered or has expired.")
        return {"thread_id": thread_id, "run_id": run_id, "approval_id": approval_id, "approved": approved}

    def _call(self, action):
        if QThread.currentThread() is self.thread():
            return self._guard(action)
        future = Future()
        with self._lock:
            if self._closed:
                raise SessionError("closed", "The profile is locked or O.R.S.I. is closing.")
            self._waiting.add(future)
            self._requested.emit((future, action))
        try:
            return future.result(CALL_SECONDS)
        except CancelledError:
            raise SessionError("closed", "The profile is locked or O.R.S.I. is closing.") from None
        except TimeoutError:
            # Either it never runs, or it is running now and its real result is worth waiting for.
            if future.cancel():
                raise SessionError("unavailable", "O.R.S.I. is busy. Try again.") from None
            return future.result()
        finally:
            with self._lock:
                self._waiting.discard(future)

    @Slot(object)
    def _perform(self, request):
        future, action = request
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(self._guard(action))
        except SessionError as error:
            future.set_exception(error)

    def _guard(self, action):
        if self._closed:
            raise SessionError("closed", "The profile is locked or O.R.S.I. is closing.")
        try:
            return action()
        except SessionError:
            raise
        except Exception as error:
            log.warning("A client operation failed (%s).", type(error).__name__)
            raise SessionError("unavailable", "O.R.S.I. could not do that.") from error

    def close(self):
        with self._lock:
            self._closed = True
            for future in self._waiting:
                future.cancel()
        self.events.close()
        for values in (self._rows, self._texts, self._expiry, self._started, self._guidance):
            values.clear()
