"""Bridge Live media and connection events to the existing conversation worker."""
from collections import deque
from dataclasses import dataclass, field, replace
import json
import logging
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal

from app.conversation.result_grounding import FileAction
from app.runtime.semantic_progress import ProgressPhase
from app.security.confidentiality import bind_recipient, capture_recipient
from app.settings.model_capabilities import CHAT_CONTRACTS
from app.voice.audio import Microphone, microphone_level
from app.voice.live import LiveConnection, PCM_RATE
from app.voice.live_audio import LiveSpeaker, PcmConverter
from app.voice.orchestrator import (
    QueueStatus, TaskState, VoiceOrchestrator, answer_parts, has_figures, spoken_summary,
)


log = logging.getLogger(__name__)

_PHASES = {
    ProgressPhase.PREPARE: "Preparing the admitted request.",
    ProgressPhase.WORK: "The existing agent is working on the request.",
    ProgressPhase.FINALIZE: "Settling the result.",
}
_TRANSCRIPT_TIMEOUT = 3.0
_IMAGE_FALLBACK_QUIET = 1.5
_PROGRESS_INTERVAL = 3.0
_UPDATE_LIFETIME = 6.0
_APPROVAL_QUEUE_NOTICE = "The current task needs approval in the app. Resolve it there, then repeat the new request."


@dataclass(frozen=True)
class _Announcement:
    connection: int
    delegation_id: str | None
    content: str
    task_id: str | None = None
    answer: tuple[str, ...] = field(default=(), repr=False)
    file_action: FileAction | None = None


class LiveVoiceController(QObject):
    changed = Signal()
    caption = Signal(str)
    activity_level = Signal(float)
    dispatch = Signal()
    stop_agent = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tasks = VoiceOrchestrator()
        self.transport = None
        self.microphone = self.speaker = None
        self._connect_audio(Microphone(self), LiveSpeaker(self))
        self.timer = QTimer(self, interval=65)
        self.timer.timeout.connect(self._tick)
        self.status = ""
        self._proposals = {}
        self._image_fallback_at = None
        self._queue_notices = {}
        self._announcements = deque()
        self._unacknowledged = None
        self._backend = None
        self._pending_progress = None
        self._last_spoken_progress = (float("-inf"), "")
        self._refresh_on_speech = False
        self._readback = None
        self._reading_worker = False
        self._auto_read_answers = True
        self._converter = None
        self.muted = False
        self._user_until = self._assistant_until = 0.0
        self._speaking = False
        self._assistant_end_ms = -1
        self._approval_blocked = False
        self._recipient = None

    def _connect_audio(self, microphone, speaker):
        self.microphone, self.speaker = microphone, speaker
        microphone.audio.connect(self._input)
        microphone.failed.connect(self.unavailable)
        speaker.failed.connect(self.unavailable)

    def use_audio(self, microphone=None, speaker=None):
        """Continue with other devices, keeping the tasks and what is still to be told."""
        self.stop(immediate=True)
        self.muted = False
        for device in (self.microphone, self.speaker):
            device.deleteLater()
        microphone, speaker = microphone or Microphone(self), speaker or LiveSpeaker(self)
        for device in (microphone, speaker):
            device.setParent(self)
        self._connect_audio(microphone, speaker)

    @property
    def speaking(self):
        return self._speaking

    @property
    def connected(self):
        return self.transport is not None and self.transport.ready and self._recipient_current()

    def _recipient_current(self):
        return self._recipient is None or self._recipient == capture_recipient(self._recipient[0])

    def start(self, backend, prefs, *, personality=None, language_code="auto"):
        recipient = capture_recipient(backend)
        if self._recipient is not None and recipient != self._recipient:
            self.reset_chat()
        else:
            self.stop(immediate=True)
        self._recipient = recipient
        self._backend = backend
        self.tasks.begin_connection()
        self.tasks.worker_label = self._selected_worker_label()
        self._auto_read_answers = prefs.live_answer_readback
        self._device = prefs.input_device
        self._set_status("Connecting to OpenAI Live…")
        connection = getattr(backend, "live_connection", None)  # A subscription has its own way in, and its own voices.
        self.transport = wire = (connection or LiveConnection)(
            self, voice=prefs.live_voice if connection is None else prefs.subscription_voice, personality=personality,
                                               language_code=language_code, worker_label=self.tasks.worker_label)
        wire.started.connect(self._ready)
        wire.audio_received.connect(self._output)
        wire.user_text.connect(self._transcript)
        wire.assistant_text.connect(self.caption.emit)
        wire.assistant_transcript.connect(self._assistant_transcript)
        wire.delegated.connect(self._delegate)
        wire.acknowledged.connect(self._acknowledge)
        wire.failed.connect(self.unavailable)
        wire.closed.connect(self._closed)
        try:
            with bind_recipient(recipient):
                backend.open_live_voice(wire, prefs.model)
        except (RuntimeError, ValueError):
            self.unavailable("The OpenAI connection is unavailable. Reconnect OpenAI or use push-to-talk.")

    def _ready(self):
        try:
            self.speaker.start()
            self.microphone.start(self._device, rate=PCM_RATE)
        except (RuntimeError, OSError):
            self.unavailable("Live audio could not start. Check your microphone and speaker, or use push-to-talk.")
            return
        if not self.connected:
            return
        self._set_status("")
        self.sync_worker_model()
        self.timer.start()
        self._send_task_snapshot()

    def _selected_worker_label(self):
        # Only pass a public catalog label into the session instructions.
        contract = CHAT_CONTRACTS.get(getattr(self._backend, "active_model", None))
        if contract is None and getattr(self._backend, "mode", None) == "subscription":
            return self._backend.catalog.current_profile.name
        return contract.name if contract else None

    def sync_worker_model(self):
        """Only send selection changes as silent context, never as commentary."""
        if self._backend is None or not self.connected:
            return
        label = self._selected_worker_label()
        if label != self.tasks.worker_label:
            if self.transport.update(json.dumps({"selected_worker_model": label})) is not None:
                self.tasks.worker_label = label

    def _send_task_snapshot(self):
        # Refresh the model's context without replaying a response or its figures.
        recent = self.tasks.recent()[-3:]
        unsettled = self.tasks.pending()
        if recent or unsettled:
            snapshot = " ".join(task.live_status for task in unsettled + recent)
            self.transport.update("Current chat's voice task states: " + snapshot)
        self._refresh_on_speech = False

    def stop(self, *, immediate=False):
        self._readback = None
        self._reading_worker = False
        self._auto_read_answers = False
        self._announcements = deque(replace(item, answer=(), file_action=None) for item in self._announcements)
        self._refresh_on_speech = False
        self.timer.stop()
        self.microphone.stop()
        self.speaker.stop()
        self._converter = None
        self._proposals.clear()
        self._image_fallback_at = None
        self._queue_notices.clear()
        self.tasks.clear_dialogue()
        self._backend = None
        self._pending_progress = None
        self._last_spoken_progress = (float("-inf"), "")
        self._user_until = self._assistant_until = 0.0
        self._speaking = False
        self._assistant_end_ms = -1
        if self.transport is not None:
            self.transport.stop(immediate=immediate)
        self.activity_level.emit(0.0)

    def reset_chat(self):
        self.stop(immediate=True)
        self.tasks = VoiceOrchestrator()
        self._approval_blocked = False
        self._announcements.clear()
        self._unacknowledged = None

    def unavailable(self, message):
        self._set_status(message)
        self.stop(immediate=True)

    def _closed(self, metrics):
        wire, self.transport = self.transport, None
        if wire is not None:
            wire.deleteLater()
        self.stop()
        self._unacknowledged = None
        log.info("Live voice session diagnostics: %s", metrics)
        self.changed.emit()

    def toggle_mute(self):
        if self.connected:
            self.muted = not self.muted
            self.changed.emit()

    def _input(self, pcm):
        if not self.connected or self.microphone.format is None:
            return
        if self._converter is None:
            rate, channels, sample_format = self.microphone.format
            self._converter = PcmConverter(rate, PCM_RATE, channels, sample_format)
        # Feed silence through the resampler so muted samples cannot leak on
        # unmute. Also silence any interpolation tail from before the mute.
        if self.muted:
            silence = self._converter.convert(bytes(len(pcm)))
            self.transport.input_audio(bytes(len(silence)))
            return
        data = self._converter.convert(pcm)
        level = microphone_level(data, "<i2")
        # The microphone can pick up Live's reply during playback.
        if not self._speaking:
            self.activity_level.emit(level)
            if level >= 0.12:
                now = monotonic()
                self._user_until = now + 0.42
                if self._image_fallback_at is not None:
                    self._image_fallback_at = now + _IMAGE_FALLBACK_QUIET
        if self.connected:
            self.transport.input_audio(data)

    def _output(self, pcm):
        level = microphone_level(pcm, "<i2")
        if level:
            self._assistant_until = max(self._assistant_until, monotonic() + 0.4)
            self._set_speaking(True)
        # Preserve provider silence to keep the audio stream continuous.
        self.speaker.play(pcm, level=level)

    def _transcript(self, delta):
        if not self.tasks.transcript(delta, privacy_only=self._approval_blocked):
            return
        if self._refresh_on_speech and delta.text.strip() and self.connected:
            self._send_task_snapshot()
        # Clear buffered speech on a confirmed interruption, never on mic
        # level alone (speaker echo) or a late fragment from an older turn.
        if (self._speaking and self.speaker.speech_pending and delta.end_ms > self._assistant_end_ms
                and delta.text.strip() and not self.muted):
            self.speaker.interrupt()
            self._set_speaking(False)
        self._reading_worker = False
        now = monotonic()
        self._image_fallback_at = now + _IMAGE_FALLBACK_QUIET
        self._user_until = max(self._user_until, now + 0.42)
        for key, (proposal, due, deadline) in self._proposals.items():
            if delta.start_ms <= proposal.offset_ms + 350:
                self._proposals[key] = proposal, min(now + 0.28, deadline), deadline

    def _assistant_transcript(self, delta):
        self._assistant_end_ms = max(self._assistant_end_ms, delta.end_ms)
        if not self._approval_blocked:
            # Keep turn timing for interruption and privacy matching, but don't
            # reintroduce a readback as evidence, including numbers in words.
            if self._reading_worker:
                delta = replace(delta, text="")
            self.tasks.transcript(delta, assistant=True)

    def _delegate(self, proposal):
        if not self._recipient_current() or proposal.id in self._proposals:
            return
        if self._approval_blocked:
            self.transport.update(_APPROVAL_QUEUE_NOTICE, proposal.id)
            self._queue_announcement(self.tasks.connection, proposal.id, _APPROVAL_QUEUE_NOTICE)
            return
        if len(self._proposals) >= 4:
            notice = "The app could not queue this request. Try again after the other work settles."
            self.transport.update(notice, proposal.id)
            self._queue_announcement(self.tasks.connection, proposal.id, notice)
            return
        # Cancel the provider's automatic acknowledgment while matching speech locally.
        self.transport.update("", proposal.id)
        now = monotonic()
        self._proposals[proposal.id] = proposal, now + 0.35, now + _TRANSCRIPT_TIMEOUT

    def _tick(self):
        if not self._recipient_current():
            self.reset_chat()
            self._set_status("The OpenAI connection changed. Reconnect Live to continue.")
            return
        now = monotonic()
        proposals = sorted(self._proposals.items(), key=lambda item: item[1][0].offset_ms)
        for key, (proposal, due, deadline) in proposals:
            if now < deadline and (now < due or now < self._user_until):
                break
            result = self.tasks.propose(proposal, wait_for_transcript=now < deadline)
            if result is None:
                # A later delegation must not consume speech before this one is resolved.
                break
            self._proposals.pop(key)
            task, reason = result
            if task is not None:
                self._task_queued(task, "The app queued the request for the selected chat model.")
            elif reason:
                self._queue_announcement(self.tasks.connection, proposal.id, reason)
        if (self._image_fallback_at is not None and not self._proposals and not self._approval_blocked
                and now >= max(self._image_fallback_at, self._user_until)):
            self._image_fallback_at = None
            task, reason = self.tasks.propose_image_from_speech()
            if task is not None:
                self._task_queued(task, "The app queued the image request. Wait for its outcome before reporting an image.")
            elif reason:
                self._queue_announcement(self.tasks.connection, None, reason)
        speech_pending = self.speaker.speech_pending
        if now >= self._assistant_until and not speech_pending:
            self._set_speaking(False)
        if self._speaking:
            self.activity_level.emit(self.speaker.output_level)
        self.pump()
        if now >= max(self._user_until, self._assistant_until) and not speech_pending and not self._proposals:
            self._announce(now)

    def _task_queued(self, task, note):
        self._queue_notices[task.id] = task.delegation_id
        self._send_state(task, note)

    def pump(self):
        # MainWindow checks admission availability before calling start_next.
        if self.tasks.active_id is None and self.tasks.pending():
            self.dispatch.emit()

    def begin_task(self):
        if not self._recipient_current():
            self.reset_chat()
            return None
        task = self.tasks.start_next()
        if task is not None:
            self._queue_notices.pop(task.id, None)
            self._last_spoken_progress = (float("-inf"), "")
            self.sync_worker_model()
            self._send_state(task, "The app is preparing to send this task.")
        return task

    def progress(self, task_id, phase):
        old = self.tasks.tasks.get(task_id)
        if old is not None and old.phase != phase:
            if task_id == self.tasks.active_id and phase == ProgressPhase.FINALIZE:
                self._pending_progress = None
            self._send_state(self.tasks.progress(task_id, phase), _PHASES[phase])

    def narrate(self, task_id, note):
        if not self.connected or not self.tasks.allows_worker_progress(task_id) or not note.strip():
            return
        # A newer update supersedes the pending one even if it cannot be spoken.
        self._pending_progress = None
        # Screen the full note before shortening could hide part of a credential or path.
        screened = self.transport.protect_commentary(note, omit_blocked=True)
        if screened != note and has_figures(note) and note.lstrip().startswith(("{", "[")):
            return  # Structured path projection can round JSON numbers.
        summary = spoken_summary(screened)
        if summary and summary != self._last_spoken_progress[1]:
            self._pending_progress = task_id, summary, monotonic()

    def approval(self, task_id, waiting):
        if task_id == self.tasks.active_id:
            self._approval_blocked = waiting
            if waiting:
                for delegation_id in self._proposals:
                    self._queue_announcement(self.tasks.connection, delegation_id, _APPROVAL_QUEUE_NOTICE)
                self._proposals.clear()
                self._image_fallback_at = None
                self.tasks.clear_transcript()
        note = ("The application is waiting for approval in the chat interface. Speech does not authorize it."
                if waiting else "The approval dialog closed. Await the settled task outcome.")
        self._send_state(self.tasks.approval(task_id, waiting), note)

    def cancel(self, task_id):
        task = self.tasks.cancel(task_id)
        if task is not None and task.state == TaskState.STOPPING:
            self._send_state(task, "Cancellation was requested. Wait for the app to report the outcome.")
            self.stop_agent.emit(task_id)
        elif task is not None:
            self._settled(task)

    def revise(self, task_id, request):
        task = self.tasks.revise(task_id, request)
        if task is None:
            return False
        self.changed.emit()
        if task.state == TaskState.STOPPING:
            self.stop_agent.emit(task.id)
        return True

    def settle(self, task_id, status, result="", *, error=False, needs_input=False, image_ready=False,
               file_action=None):
        task = self.tasks.settle(task_id, status, result, error=error, needs_input=needs_input,
                                 image_ready=image_ready)
        if task is not None:
            self._approval_blocked = False
            allowed = (not image_ready and self.connected and task.state == TaskState.COMPLETED
                       and task.connection == self.tasks.connection and self.tasks.allows_automatic_speech(task))
            action = file_action if allowed and isinstance(file_action, FileAction) else None
            answer = ()
            can_report = file_action is None or (action is not None and not action.failed)
            if allowed and self._auto_read_answers and result and can_report:
                # Screen the entire original before clipping or removing source links.
                screened = self.transport.protect_commentary(result, omit_blocked=True)
                if screened == result or not (has_figures(result) and result.lstrip().startswith(("{", "["))):
                    answer = answer_parts(screened)
            self._settled(task, answer=answer, file_action=action)

    def _settled(self, task, *, answer=(), file_action=None):
        self._queue_notices.pop(task.id, None)
        if self._pending_progress is not None and self._pending_progress[0] == task.id:
            self._pending_progress = None
        note = f"{task.live_status} Status only. Do not infer the result from progress."
        # Invalidate interim findings even while playback delays final speech.
        # Only the later dispatch may release a screened, authorized excerpt.
        self._send_state(task, "Final state. Discard interim findings.")
        # A follow-up can interrupt playback or precede the spoken announcement.
        self._refresh_on_speech = True
        self._queue_announcement(task.connection, task.delegation_id, note, task_id=task.id,
                                 answer=answer, file_action=file_action)

    def _readback_task(self, task_id):
        task = self.tasks.tasks.get(task_id)
        if self.connected and task is not None and task.state == TaskState.COMPLETED and task.result:
            return task

    def _excerpt(self, task):
        if task is None:
            return ""
        excerpt = self.transport.protect_commentary(task.result, omit_blocked=True)
        # Path projection can collapse distinct labels or reserialize JSON
        # decimals through a float. Never approve a changed numerical answer.
        if excerpt != task.result and has_figures(task.result):
            return ""
        return excerpt

    def can_readback(self, task_id):
        return bool(self._excerpt(self._readback_task(task_id)))

    def readback_preview(self, task_id):
        """Reserve one review of the exact excerpt on the current connection."""
        task = self._readback_task(task_id)
        excerpt = self._excerpt(task)
        self._readback = (self.transport, task, excerpt) if excerpt else None
        return self._readback

    def send_approved_readback(self, preview):
        if preview is None or preview is not self._readback:
            return False
        self._readback = None
        transport, task, excerpt = preview
        if self.transport is not transport or self._readback_task(task.id) is not task:
            return False
        if self._send_readback(task, (excerpt,)) is None:
            return False
        # A manual readback can precede the next quiet moment.
        for index, queued in enumerate(self._announcements):
            if queued.task_id == task.id:
                if index or self._unacknowledged is None:
                    del self._announcements[index]
                break
        return True

    def _send_readback(self, task, parts):
        origin = task.delegation_id if task.connection == self.tasks.connection else None
        # Send one speakable final result. Earlier parts supply context for
        # that single answer, never a sequence of competing announcements.
        messages = []
        for index, part in enumerate(parts, 1):
            position = f" (part {index}/{len(parts)})" if len(parts) > 1 else ""
            kind = "Approved readback" if index == len(parts) else "Silent answer context"
            messages.append(f"{kind} for {task.label}{position}:\n{part}")
        if any(self.transport.protect_commentary(text, omit_blocked=True) != text for text in messages):
            return None
        for text in messages[:-1]:
            if self.transport.update(text, origin) is None:
                return None
        event_id = self.transport.update(messages[-1], origin, speak=True)
        if event_id is not None:
            self._reading_worker = True
        return event_id

    def _queue_announcement(self, connection, delegation_id, content, *, task_id=None, answer=(),
                            file_action=None):
        if len(self._announcements) >= 12:
            # Preserve the in-flight head while retaining the latest outcomes.
            del self._announcements[1]
        self._announcements.append(_Announcement(connection, delegation_id, content, task_id, answer, file_action))

    def _send_state(self, task, note):
        if task is not None:
            if self.connected:
                origin = task.delegation_id if task.connection == self.tasks.connection else None
                self.transport.update(f"{task.live_status} {note}", origin)
            self.changed.emit()

    def _announce(self, now):
        if not self.connected:
            return
        if self._unacknowledged is not None:
            if now - self._unacknowledged[1] >= 8:
                self.unavailable("Live could not confirm delivery. Reconnect for the task update, or see chat.")
            return
        # A completion waiting behind a stale "working" reply already answers
        # the question. Never announce the old state before the actual result.
        while self._announcements and isinstance(self._announcements[0].content, QueueStatus):
            queued = self._announcements[0]
            current = self.tasks.queue_status()
            if queued.content == current:
                break
            if not any(item.task_id for item in self._announcements):
                self._announcements[0] = replace(queued, content=QueueStatus(current))
                break
            self._announcements.popleft()
        if not self._announcements:
            if self._queue_notices:
                task_id, origin = next(iter(self._queue_notices.items()))
                if self.transport.update("Your request is queued. It will start when the worker is free.", origin, speak=True):
                    self._reading_worker = False
                    del self._queue_notices[task_id]
                    self._assistant_until = now + 0.65
            else:
                self._announce_active_task(now)
            return
        queued = self._announcements[0]
        same_connection = queued.connection == self.tasks.connection
        event_id = None
        confirmation = None
        if queued.answer or queued.file_action:
            # Consume once. A reconnect or missing acknowledgement can only replay status.
            self._announcements[0] = replace(queued, answer=(), file_action=None)
            task = self.tasks.tasks.get(queued.task_id)
            if (same_connection and task is not None and task.state == TaskState.COMPLETED
                    and self.tasks.allows_automatic_speech(task)):
                if queued.answer and self._auto_read_answers:
                    event_id = self._send_readback(task, queued.answer)
                if event_id is None and queued.file_action:
                    action = queued.file_action
                    key = "failed_action" if action.failed else "verified_action"
                    confirmation = json.dumps({"task": task.number, key: action.capability,
                                               **dict(action.fields)})
        if event_id is None:
            origin = queued.delegation_id if same_connection else None
            event_id = self.transport.update(confirmation or queued.content, origin, speak=True)
            if event_id is not None:
                self._reading_worker = confirmation is not None
        if event_id is not None:
            self._unacknowledged = event_id, now

    def _announce_active_task(self, now):
        task = self.tasks.tasks.get(self.tasks.active_id)
        if task is None or task.state not in (TaskState.RUNNING, TaskState.APPROVAL):
            return
        origin = task.delegation_id if task.connection == self.tasks.connection else None
        if self._pending_progress is None:
            return
        task_id, text, received = self._pending_progress
        if (task_id != task.id or now - received > _UPDATE_LIFETIME
                or not self.tasks.allows_worker_progress(task.id)):
            self._pending_progress = None
            return
        if task.state != TaskState.RUNNING or task.phase == ProgressPhase.FINALIZE:
            return
        if now - self._last_spoken_progress[0] < _PROGRESS_INTERVAL:
            return
        self._pending_progress = None
        if has_figures(text):
            prefix = "Interim worker update, task still running. Speak these figures exactly:\n"
        else:
            prefix = "Progress while the task is still running: "
        event_id = self.transport.update(prefix + text, origin, speak=True)
        if event_id:
            self._reading_worker = has_figures(text)
            self._last_spoken_progress = now, text
            self._assistant_until = now + 0.65

    def _acknowledge(self, event_id):
        if self._unacknowledged is not None and event_id == self._unacknowledged[0]:
            self._unacknowledged = None
            self._announcements.popleft()
            # Allow Live to start speaking before asking it to announce again.
            self._assistant_until = max(self._assistant_until, monotonic() + 0.65)

    def _set_status(self, status):
        self.status = status
        self.changed.emit()

    def _set_speaking(self, speaking):
        if speaking != self._speaking:
            self._speaking = speaking
            self.changed.emit()
