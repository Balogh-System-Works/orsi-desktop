"""In-memory push-to-talk recording for OpenAI's completed-audio transcription."""
from io import BytesIO
import wave

from app.voice.recognizer import SpeechInputError, mono_pcm16


class GptTranscribeRecognizer:
    MAX_CAPTURE_BYTES = 12_000_000

    def __init__(self, transcribe, *, prepare=None):
        self.transcribe = transcribe
        self.prepare = prepare
        self.pcm = bytearray()
        self.cancel()

    def initialize(self):
        if self.transcribe is None:
            raise SpeechInputError("GPT Transcribe needs a connected OpenAI account.")

    def start_stream(self):
        self.cancel()
        if self.prepare is not None:
            self.prepare()

    def accept_audio(self, pcm, rate, channels, sample_format):
        if self.captured_bytes + len(pcm) > self.MAX_CAPTURE_BYTES:
            raise SpeechInputError("The recording is too long for GPT Transcribe. Try a shorter recording.")
        self.captured_bytes += len(pcm)
        self.rate = rate
        # A microphone callback (including the release tail) can split a frame.
        if self.remainder:
            pcm = self.remainder + pcm
        frame_size = channels * (2 if sample_format == "<i2" else 4)
        usable = len(pcm) // frame_size * frame_size
        self.remainder = pcm[usable:]
        if not usable:
            return
        frames = memoryview(pcm)[:usable]
        if channels != 1 or sample_format != "<i2":
            frames = memoryview(mono_pcm16(frames, channels, sample_format)).cast("B")
        self.has_signal = self.has_signal or any(frames)
        self.pcm.extend(frames)

    def get_partial(self):
        return ""

    def finalize(self, *, cancellation=None):
        try:
            if not self.has_signal:
                return ""
            with BytesIO() as payload:
                with wave.open(payload, "wb") as wav:
                    wav.setparams((1, 2, self.rate, 0, "NONE", "not compressed"))
                    wav.writeframes(self.pcm)
                return self.transcribe(payload.getvalue(), cancellation=cancellation)
        finally:
            self.cancel()

    def cancel(self):
        self.pcm.clear()
        self.rate = None
        self.remainder = b""
        self.captured_bytes = 0
        self.has_signal = False

    def shutdown(self):
        self.cancel()
