"""GPT-Live for another client, which brings its own microphone and speaker.

The conversation, its tasks and their reviews stay with the thread on the desktop.
Only sound and the state of the call travel to the client.
"""
from threading import Lock
from time import monotonic

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from app.voice.live import PCM_RATE

BYTES_PER_SECOND = PCM_RATE * 2
_SILENT_SECONDS = 12     # A phone that was put away stops sending without saying so.
_WAITING_BYTES = 5 * BYTES_PER_SECOND
_PIECE_BYTES = BYTES_PER_SECOND * 160 // 1000
_PLAYBACK_DELAY = 0.5    # The network and the buffer of the page, which holds 0.3 seconds or more.


class PhoneMicrophone(QObject):
    audio = Signal(bytes)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.format = None
        self._heard, self._waiting = 0.0, bytearray()
        self._pace = QTimer(self, interval=20, singleShot=True)
        self._pace.timeout.connect(self._pass_on)
        self._watchdog = QTimer(self, interval=1000)
        self._watchdog.timeout.connect(self._check)

    def start(self, _device, *, rate):
        self.format, self._heard = (rate, 1, "<i2"), monotonic()
        self._watchdog.start()

    def feed(self, pcm):
        if self.format is not None:
            self._heard = monotonic()
            self._waiting += pcm
            if not self._pace.isActive():
                self._pass_on()

    def _pass_on(self):
        """After a stall, sound arrives all at once. OpenAI gets it at up to eight times the normal pace."""
        if self._waiting and self.format is not None:
            piece = bytes(self._waiting[:_PIECE_BYTES])
            del self._waiting[:_PIECE_BYTES]
            self._pace.start()
            self.audio.emit(piece)

    def _check(self):
        if monotonic() - self._heard > _SILENT_SECONDS:
            self.failed.emit("The other device stopped sending sound. Start voice again to keep talking.")

    def stop(self, *, flush=False):
        self.format = None
        self._waiting.clear()
        self._pace.stop()
        self._watchdog.stop()
        return b""


class PhoneSpeaker(QObject):
    """Hands sound to the client and keeps time here, because it is played there."""
    failed = Signal(str)
    output_level = 0.0  # The client draws the level of what it plays.

    def __init__(self, send, parent=None):
        super().__init__(parent)
        self._send = send
        self._ends = self._speech_ends = 0.0

    def start(self):
        self._ends = self._speech_ends = 0.0

    @property
    def speech_pending(self):
        return monotonic() < self._speech_ends

    def play(self, pcm, *, level=0.0):
        self._send(pcm)
        self._ends = max(self._ends, monotonic() + _PLAYBACK_DELAY) + len(pcm) / BYTES_PER_SECOND
        if level:
            self._speech_ends = self._ends

    def interrupt(self):
        self._send({"kind": "interrupt"})
        self._ends = self._speech_ends = 0.0

    def stop(self):
        self._ends = self._speech_ends = 0.0


class VoiceCall(QObject):
    """One client talking to one thread. Everything but feed runs on the application thread."""
    _heard = Signal(bytes)

    def __init__(self, view, send, finished, parent=None):
        super().__init__(parent)
        self.view, self._send, self._finished = view, send, finished
        self.microphone, self.speaker = PhoneMicrophone(), PhoneSpeaker(send)
        self.live = None
        self._lock, self._waiting = Lock(), 0
        self._shown, self._over = None, False
        self._heard.connect(self._hear, Qt.ConnectionType.QueuedConnection)

    def start(self, prefs):
        self.live = self.view.start_client_voice(self.microphone, self.speaker, prefs)
        self.live.changed.connect(self._changed)
        self._changed()

    def feed(self, pcm):
        """Sound from the client, from any thread. False when the desktop can't keep up."""
        with self._lock:  # Held for the signal as well, because a call that is over is about to be deleted.
            if self._over:
                return True
            if self._waiting + len(pcm) > _WAITING_BYTES:
                return False
            self._waiting += len(pcm)
            self._heard.emit(pcm)
        return True

    @Slot(bytes)
    def _hear(self, pcm):
        with self._lock:
            self._waiting -= len(pcm)
        if not self._over:
            self.microphone.feed(pcm)

    def _changed(self):
        if self.live is None:
            return
        if self._over:
            if self.live.transport is None:
                self._leave()
            return
        if self.live.transport is None:
            return self.end(self.live.status or "Voice ended.")
        shown = {"kind": "state", "thread_id": self.view.service.store.session_id,
                 "connected": self.live.connected, "status": self.live.status}
        if shown != self._shown:
            self._shown = shown
            self._send(shown)

    def mute(self, muted):
        if not self._over and self.live.muted != muted:
            self.live.toggle_mute()

    def end(self, message=""):
        """Hang up. A task that already runs continues in the thread."""
        if self._over:
            return
        with self._lock:
            self._over = True
        self._send({"kind": "ended", "message": message})
        if self.live is None or self.live.transport is None:
            self._leave()
        else:
            self.live.stop()  # Its connection closes in a moment, then _changed leaves.

    def _leave(self):
        self.live = None  # This can run inside its signal, so the connections end with this object.
        self._finished(self)
        self.deleteLater()
