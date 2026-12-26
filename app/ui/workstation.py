"""One profile generation of Desktop execution, independent of view visibility."""
from collections import deque
from time import time

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot
from shiboken6 import delete, isValid

from app.conversation.guidance import GuidanceRefused
from app.runtime.semantic_progress import SemanticProgress


class WorkstationRuntime(QObject):
    """Keep the original service, settings and approval authority for a whole unlock.

    All state transitions run on the application thread. Workers deliver queued
    observations. No timer polls inference, no prompt is replayed on activation.
    """

    _review = Signal(object)
    approval_requested = Signal(object)
    preview_changed = Signal(str)
    progress_changed = Signal(object, object)
    guidance_changed = Signal(object, str)
    step_done = Signal(object)
    turn_stopped = Signal()
    changed = Signal()

    def __init__(self, service, inference):
        super().__init__()
        self.service = service
        self.inference = inference
        self.turn_thread = None
        self.turn = None
        self.progress = None
        self.partial_text = ""
        self.guidance = {}  # What the user added to the latest turn, and whether it was read.
        self.pending_approval = None
        self.cancelling = False
        self.revoked = False
        self.admit = None
        self.failed = False
        self._forget_turn()
        self._review.connect(self._receive_review, Qt.ConnectionType.QueuedConnection)
        bind = getattr(service, "set_approval_requester", None)
        if callable(bind):
            bind(self._review.emit)

    def _forget_turn(self):
        """What clients other than the window show of the latest turn."""
        self.started_at = None
        self.failure = ""
        self.activity = ""
        self.steps = deque(maxlen=40)  # As many as the window keeps.
        self.image_ratio = None  # Set while the turn generates an image.

    def start(self, worker):
        if (self.revoked or self.turn is not None or worker.service is not self.service
                or self.admit is not None and not self.admit()):
            raise RuntimeError("The workstation cannot admit this turn.")
        self.turn = worker
        self.failed = False
        self.progress = SemanticProgress(worker.task_id, worker.run_id)
        self.partial_text = ""
        self.guidance = {}
        self._forget_turn()
        self.started_at = time()
        self.cancelling = False
        thread = self.turn_thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.text_updated.connect(self._preview)
        worker.progress.connect(self._advance)
        worker.guidance.connect(self._guided)
        worker.activity.connect(self._act)
        worker.narrative.connect(self._step)
        worker.finished.connect(thread.quit)
        worker.failed.connect(self._failed)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._settled)
        thread.start()
        self.changed.emit()

    @Slot(object)
    def _failed(self, text):
        if self.sender() is self.turn:
            self.failed, self.failure = True, str(text)

    @Slot(str)
    def _act(self, text):
        if not self.revoked and self.sender() is self.turn and not self.progress.closed:
            self.activity = text
            self.changed.emit()

    @Slot(object)
    def _step(self, event):
        if (not self.revoked and self.sender() is self.turn and not self.progress.closed
                and (event.task_id, event.run_id) == (self.progress.task_id, self.progress.run_id)):
            self.steps.append(event.item)
            self.step_done.emit(event.item)

    def image_started(self, ratio):
        """The window decided the shape of the picture. Other clients show the same one."""
        self.image_ratio = ratio
        self.changed.emit()

    @Slot(object)
    def _advance(self, event):
        if (self.revoked or self.sender() is not self.turn or self.progress.closed
                or (event.task_id, event.run_id) != (self.progress.task_id, self.progress.run_id)):
            return
        self.progress_changed.emit(event, self.progress.advance(event))

    @Slot(str)
    def _preview(self, text):
        if not self.revoked and self.sender() is self.turn and not self.progress.closed:
            # A continuation can start with an empty delta. Keep the prior
            # preview until its replacement arrives, as the chat surface does.
            if text:
                self.partial_text = text
            self.preview_changed.emit(text)

    @property
    def takes_guidance(self):
        """Whether the user can add to the running turn. Spoken tasks take their changes by voice."""
        return (self.turn is not None and not self.cancelling and not self.revoked
                and getattr(self.turn, "voice_task_id", None) is None
                and getattr(self.service, "supports_guidance", False) is True)

    def guide(self, text, guidance_id=None):
        if not self.takes_guidance:
            raise GuidanceRefused("stale", "O.R.S.I. is not working on this anymore. Send it as a new message.")
        return self.service.guide(text, guidance_id)

    @Slot(object)
    def _guided(self, change):
        if self.revoked or self.sender() is not self.turn:
            return
        item, state = change
        self.guidance[item.guidance_id] = item, state
        self.guidance_changed.emit(item, state)
        self.changed.emit()

    @Slot(object)
    def _receive_review(self, record):
        if self.revoked:
            return  # The service is already shutting down or revoked.
        try:
            status = self.service.approval_status(record.approval_id)
        except (LookupError, ValueError):
            return
        if status != "pending":
            return
        if self.pending_approval is not None:
            if self.pending_approval.approval_id != record.approval_id:
                self.service.resolve_approval(record.approval_id, False)
            return
        self.pending_approval = record
        if self.progress is not None:
            self.progress.waiting = True
        self.approval_requested.emit(record)
        self.changed.emit()

    def review_finished(self):
        self.pending_approval = None
        if self.progress is not None:
            self.progress.waiting = False
        self.changed.emit()

    def cancel(self):
        cancel = getattr(self.service, "cancel_current_task", None)
        if callable(cancel) and cancel():
            self.cancelling = True
            self.changed.emit()
        return self.cancelling

    def revoke(self):
        self.revoked = True
        self.partial_text = ""
        self.guidance = {}
        self._forget_turn()
        self.pending_approval = None

    @Slot()
    def _settled(self):
        self.progress.finish()
        worker, thread = self.turn, self.turn_thread
        self.turn_thread = self.turn = None
        self.partial_text = ""
        self.cancelling = False
        self.turn_stopped.emit()
        self.changed.emit()
        # The error of a stopped or failed task holds its worker in a reference cycle. Garbage
        # collection would destroy it later on any thread, which can corrupt memory.
        thread.wait()
        if isValid(worker):
            delete(worker)
        thread.deleteLater()

    def shutdown(self):
        """Release the conversation and close any inference it does not own."""
        shutdown = getattr(self.service, "shutdown", None)
        close = getattr(self.inference, "close", None)
        inference_released = False
        try:
            if callable(shutdown):
                shutdown()
                inference_released = getattr(self.service, "inference", None) is self.inference
        finally:
            if not inference_released and callable(close):
                close()
