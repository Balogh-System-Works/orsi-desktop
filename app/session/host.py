"""The same thread operations the window uses, callable from any other thread.

Every change runs on the application thread through the existing runtimes, so there
is one owner of runs, approvals and settings. Nothing here listens on a network.
"""
from collections import OrderedDict
from concurrent.futures import CancelledError, Future
from io import BytesIO
import logging
import re
from threading import Lock
from time import monotonic, time
import wave

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from app.conversation.guidance import GuidanceRefused
from app.conversation.titles import navigation_title
from app.security.confidentiality import SUBSCRIPTION_MODES
from app.session.events import EventLog, SessionError

log = logging.getLogger(__name__)


def is_temporary(view):
    """Whether a chat is never saved."""
    return getattr(view.service, "temporary", None) is not None
CALL_SECONDS = 10
MAX_TEXT = 100_000
MAX_FAILURE = 4000
MAX_UPLOAD = 50_000_000
MAX_RECORDING = 12_100_000
_MAX_UPLOADS = 40
_UPLOAD_SECONDS = 2 * 60 * 60
_FILE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_REMEMBERED_PICTURES = 2000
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
        self._pictures = OrderedDict()
        self._uploads = OrderedDict()  # Files sent ahead of their message, until it is sent or they expire.
        self._sent_files = {}
        self._starting = set()
        self._voice = None
        self._saved_choices = {}  # What each provider's new threads start with, and the choices it was read with.
        self._waiting = set()
        self._lock = Lock()
        self._closed = False
        self._requested.connect(self._perform, Qt.ConnectionType.QueuedConnection)

    # Observations, on the application thread.

    def attach(self, view):
        view.runtime.preview_changed.connect(lambda text: self._text(view, text))
        view.runtime.progress_changed.connect(lambda *_: self.sync())
        view.runtime.step_done.connect(lambda item: self._step(view, item))
        view.runtime.turn_stopped.connect(lambda: self._drop_unsent_files(view))

    @staticmethod
    def _step_row(item):
        from app.ui.progress_timeline import operation_label
        if item.operation is None:
            return {"text": item.text.strip()[:4000], "operation": None, "success": True}
        return {"text": str(operation_label(item.operation, item.success)), "operation": str(item.operation),
                "success": bool(item.success)}

    def _step(self, view, item):
        turn = view.runtime.turn
        if not self._closed and not is_temporary(view) and turn is not None and (item.operation is not None or item.text.strip()):
            self.events.publish("step", {"thread_id": view.service.store.session_id, "run_id": turn.run_id,
                                         **self._step_row(item)})

    def _text(self, view, text):
        turn = view.runtime.turn
        if self._closed or is_temporary(view) or turn is None or not text:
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
        settings = self._effective()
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

    def _effective(self):
        """The choices that apply on the desktop now. Clients can only change the model and its effort."""
        from app.voice.models import DEFAULT_LIVE_MODEL, LIVE_MODELS
        window, root = self._threads.owner.window, self._threads.root
        voice = getattr(window.service, "voice_settings", None)
        chosen = getattr(voice.current, "model", None) if voice else None
        memory = getattr(root, "memory", None)
        inference = getattr(window.service, "inference", None)
        return {"review_required": bool(window._tool_approval_required),
                "greeting": window._greeting_message,
                "image_generation": bool(getattr(window.service, "image_generation_enabled", False)),
                "memory": None if memory is None or not getattr(window.service, "uses_memory", True) else bool(memory.settings.enabled),
                "live_models": list(LIVE_MODELS) if voice else [],
                "live_model": chosen if chosen in LIVE_MODELS else DEFAULT_LIVE_MODEL,
                "models": self._models(window, "cloud"),
                **{mode + "_models": self._models(window, mode) for mode in SUBSCRIPTION_MODES
                   if getattr(inference, mode, None) is not None},
                "new_thread": {**self._model(window, new=True),
                               "directory": str(getattr(window.service, "selected_directory", None) or "") or None}}

    def _model(self, view, *, new=False):
        """The model of the next message in a view, or in a thread that is opened next."""
        from app.settings.model_capabilities import profile_label
        mode = getattr(view.service.inference, "mode", None)
        catalog = self._catalog(view, mode)
        if catalog is None:
            return {"mode": mode, "model": view.composer_model_selector.currentText() or None, "model_id": None,
                    "reasoning": None}
        profile = (self._saved(mode, catalog) if new else catalog).current_profile
        return {"mode": mode, "model": profile_label(profile), "model_id": profile.id, "reasoning": profile.reasoning_effort}

    @staticmethod
    def _catalog(view, mode):
        """The models of one provider in a view. This computer has none to choose from here."""
        inference = view.service.inference
        if mode in SUBSCRIPTION_MODES:
            return getattr(getattr(inference, mode, None), "catalog", None)
        return getattr(inference, "cloud_model_catalog", None) if mode == "cloud" else None

    def _models(self, view, mode):
        """The models of a provider to choose from, each with its levels and the one it was last used with."""
        from app.settings.model_capabilities import profile_label
        catalog = self._catalog(view, mode)
        if catalog is None:
            return []
        efforts = self._saved(mode, catalog).choices[1]
        return [{"id": profile.id, "name": profile_label(profile), "efforts": list(profile.supported_reasoning_efforts),
                 "reasoning": efforts.get(profile.id, profile.reasoning_effort)} for profile in catalog.profiles]

    def _saved(self, mode, catalog):
        """The saved choices, which threads start with. Every change of them goes through a loaded view or choose."""
        now = [(view, other.choices) for view in self._threads.views
               if (other := self._catalog(view, mode)) is not None]
        read_with, saved = self._saved_choices.get(mode, (None, None))
        if saved is None or now != read_with:
            try:
                saved = catalog.reopened()
            except (OSError, ValueError) as error:
                log.warning("The saved model choice could not be read (%s).", type(error).__name__)
                saved = catalog
            self._saved_choices[mode] = now, saved
        return saved

    @staticmethod
    def _activity(view):
        """The sentence that the window shows for this moment."""
        from app.ui.status import progress_sentence
        runtime = view.runtime
        if runtime.cancelling:
            return "Stopping…"
        return str(progress_sentence(runtime.progress.phase) if view._semantic_progress_enabled else runtime.activity)

    def _describe(self):
        from app.ui.approvals import approval_texts
        from app.ui.threads import status
        threads, rows, reviews, guidance = self._threads, {}, {}, {}
        live = threads.shared()
        for identity, record in threads.records.items():
            view = live.get(identity)
            if identity in threads.temporary:
                continue  # Temporary chats stay in the window they were opened in.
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
                **(self._model(view) if view else dict.fromkeys(("mode", "model", "model_id", "reasoning"))),
                "failure": (view.runtime.failure[:MAX_FAILURE] or None) if view and turn is None else None,
                "run": None if turn is None else {
                    "run_id": turn.run_id, "task_id": turn.task_id,
                    "turn_id": getattr(view.service, "active_turn_id", None),
                    "phase": str(view.runtime.progress.phase), "stopping": view.runtime.cancelling,
                    "takes_guidance": view.runtime.takes_guidance,
                    "started_at": round(view.runtime.started_at), "activity": self._activity(view),
                    "image_ratio": view.runtime.image_ratio},
                "guidance": guidance[identity],
                "approval": None if review is None else {
                    "approval_id": review.approval_id, "capability": review.capability, "resource": review.resource,
                    **dict(zip(("title", "heading"), approval_texts(review))),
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
            steps = {view.service.store.session_id: [self._step_row(item) for item in view.runtime.steps
                                                     if item.operation is not None or item.text.strip()]
                     for view in self._threads.views if view.runtime.turn is not None}
            return {"generation": self.events.generation, "cursor": self.events.cursor, "now": time(),
                    "settings": self._settings, "threads": [
                        dict(row, partial_text=texts.get(identity, ""), steps=steps.get(identity, []))
                        for identity, row in self._rows.items()]}
        return self._call(read)

    def history(self, thread_id, *, cursor=None, limit=20):
        """Saved messages of one thread, a page at a time from the newest."""
        def find():
            view = self._threads.shared().get(thread_id)
            if thread_id not in self._rows:
                raise SessionError("not_found", "This thread is unavailable.")
            return (view.service if view else self._threads.root).store
        try:
            page = self._read(find, lambda store: store.read_session_page(thread_id, cursor=cursor, limit=limit))
        except SessionError:
            raise
        except Exception as error:
            log.warning("Thread history could not be read (%s).", type(error).__name__)
            raise SessionError("unavailable", "Reopen the thread to read its messages.") from error
        return {"thread_id": thread_id, "next_cursor": page["next_cursor"],
                "messages": [self._message(thread_id, item) for item in page["messages"]]}

    def _read(self, find, read):
        """Read saved data, once more if the desktop unloaded the thread in the meantime."""
        source = self._call(find)
        try:
            return read(source)
        except Exception:
            again = self._call(find)
            if again is source:
                raise
            return read(again)

    def _message(self, thread_id, item):
        from app.session.content import code_colors, notice
        pictures = [reference for reference in (*item.attachments, *item.generated_images) if reference.kind == "image"]
        with self._lock:
            for reference in pictures:
                self._pictures[thread_id, reference.id] = reference
                self._pictures.move_to_end((thread_id, reference.id))
            while len(self._pictures) > _REMEMBERED_PICTURES:
                self._pictures.popitem(last=False)
        return {"role": item.role, "content": item.content, "at": item.timestamp, "turn_id": item.turn_id,
                "stopped": item.stopped, "skill": item.skill_name, "notice": notice(item),
                "colors": code_colors(item.content) if item.role == "assistant" else [],
                "images": [{"id": reference.id, "name": reference.name} for reference in pictures],
                "files": [*(reference.name for reference in item.attachments if reference.kind != "image"),
                          *(file.filename for file in item.generated_files)],
                "interactive": item.interactive_response is not None,
                "guidance": [{"text": added.text, "at": added.timestamp} for added in item.guidance]}

    def picture(self, thread_id, picture_id, *, full=False):
        """One picture of a message that was already read here, as (bytes, media type)."""
        from app.session.content import picture

        def find():
            with self._lock:
                reference = self._pictures.get((thread_id, picture_id))
            if reference is None or thread_id not in self._rows:
                raise SessionError("not_found", "Open the thread again to see this picture.")
            references.append(reference)
            view = self._threads.shared().get(thread_id)
            return (view.service if view else self._threads.root).store.attachment_store

        def load(store):
            with store.open(references[-1]) as stream:
                return stream.read()
        references = []
        try:
            content = self._read(find, load)
        except SessionError:
            raise
        except Exception as error:
            log.warning("A saved picture could not be read (%s).", type(error).__name__)
            raise SessionError("unavailable", "This saved picture is unavailable.") from error
        return picture(content, full=full)

    def start(self, text, *, request_id, generation, thread_id=None, files=()):
        """Send one message, or open a thread with it. Repeating a request_id never sends twice."""
        if not isinstance(files, (list, tuple)) or not all(isinstance(item, str) for item in files):
            raise SessionError("invalid", "The files of this message could not be read.")
        if not isinstance(text, str) or not (text.strip() or files) or len(text) > MAX_TEXT:
            raise SessionError("invalid", f"Send between 1 and {MAX_TEXT:,} characters.")
        self._check_request_id(request_id)
        text, files = text.strip(), tuple(dict.fromkeys(files))
        if not files:
            return self._call(lambda: self._start(text, request_id, generation, thread_id))
        return self._start_with_files(text, request_id, generation, thread_id, files)

    def _start_with_files(self, text, request_id, generation, thread_id, files):
        """Copy the files into the thread that gets them, without holding up the application."""
        asked, copies, opened = (thread_id, text, files), [], None

        def begin():
            self._check_start(generation, thread_id)
            if repeated := self._repeated(request_id, asked):
                return repeated, None, None
            if request_id in self._starting:
                raise SessionError("busy", "This message is being sent.")
            sources = [self._uploads.get(identity) for identity in files]
            if None in sources:
                raise SessionError("not_found", "A file is not available anymore. Attach it again.")
            view = self._threads.open_for_client(thread_id)
            self._starting.add(request_id)
            return None, view, [source[0] for source in sources]
        repeated, opened, sources = self._call(begin)
        if repeated:
            return repeated
        view, loaded = opened
        store = view.service.store.attachment_store
        try:
            from app.runtime.cancellation import CancellationToken
            for source in sources:
                copies.append(store.copy_for_reply(source, conversation_id=view.service.store.session_id,
                                                   cancellation=CancellationToken()))
            result = self._call(lambda: self._start(text, request_id, generation, thread_id, asked=asked,
                                                    files=tuple(copies), opened=opened))
        except Exception as error:
            self._discard(store, copies)
            self._later(lambda: self._threads.leave_client_view(view, loaded))
            if isinstance(error, SessionError):
                raise
            log.warning("Files could not be added to a message (%s).", type(error).__name__)
            raise SessionError("unavailable", "The files could not be added. Try again.") from error
        finally:
            self._later(lambda: self._starting.discard(request_id))
        for identity in files:
            self.drop(identity)
        return result

    @property
    def _store(self):
        return self._threads.root.store.attachment_store

    def upload(self, content, name, *, thread_id=None):
        """Keep one file for a message that is still being written, checked like in the window."""
        from app.conversation.attachment_processing import AttachmentProcessor
        from app.conversation.cloud_attachments import prepare_cloud_attachment
        from app.inference.attachments import AttachmentError
        name = _FILE_NAME.sub("_", str(name)).strip(" .")[-200:].strip(" .") or "File"
        if not 0 < len(content) <= MAX_UPLOAD:
            raise SessionError("invalid", "This file is empty." if not content else "Files can be up to 50 MB.")

        def find():
            view = self._threads.shared().get(thread_id) or self._threads.owner.window
            return self._store, getattr(view.service.inference, "mode", "local") == "cloud"
        store, cloud = self._call(find)
        reference = None
        try:
            reference = store.import_bytes(bytes(content), name=name, draft=True)
            prepared = (prepare_cloud_attachment(store, reference) if cloud
                        else AttachmentProcessor(store).prepare(reference))
            self._call(lambda: self._keep(reference))
        except Exception as error:
            if reference is not None:
                self._discard(store, [reference])
            if isinstance(error, SessionError):
                raise
            if isinstance(error, AttachmentError):
                raise SessionError("invalid", str(error)) from None
            log.warning("A file could not be prepared (%s).", type(error).__name__)
            raise SessionError("unavailable", "The attachment could not be prepared. Try another file.") from error
        return {"file_id": reference.id, "name": reference.name, "kind": reference.kind,
                "detail": prepared.processed.summary}

    def _keep(self, reference):
        now = monotonic()
        while self._uploads and (len(self._uploads) >= _MAX_UPLOADS
                                 or now - next(iter(self._uploads.values()))[1] > _UPLOAD_SECONDS):
            self._discard(self._store, [self._uploads.popitem(last=False)[1][0]])
        self._uploads[reference.id] = reference, now

    def drop(self, file_id):
        """Forget a file that will not be sent, or was copied into its thread."""
        found = self._call(lambda: self._uploads.pop(file_id, None))
        if found is not None:
            self._discard(self._store, [found[0]])
        return {"file_id": file_id}

    @staticmethod
    def _discard(store, references):
        """Remove drafts. What a thread has saved is no draft anymore and stays."""
        for reference in references:
            try:
                store.discard_draft(reference)
            except Exception as error:
                log.warning("An unsent file could not be removed (%s).", type(error).__name__)

    def _drop_unsent_files(self, view):
        files = self._sent_files.pop(view, ())
        if files and not self._closed:
            self._discard(view.service.store.attachment_store, files)

    def transcribe(self, recording, *, thread_id=None):
        """The words of one WAV recording, by GPT Transcribe."""
        from app.security.confidentiality import bind_recipient, capture_recipient
        from app.voice.gpt_transcribe import GptTranscribeRecognizer
        from app.voice.recognizer import SpeechInputError
        try:
            with wave.open(BytesIO(recording)) as wav:
                kind = wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()
                rate, sound = wav.getframerate(), wav.readframes(wav.getnframes())
        except (wave.Error, EOFError, ValueError, OverflowError):
            kind = None
        if kind != (1, 2, "NONE") or not 8000 <= rate <= 48000:
            raise SessionError("invalid", "This recording could not be read.")

        def find():
            view = self._threads.shared().get(thread_id) or self._threads.owner.window
            inference = view.service.inference
            if getattr(inference, "mode", None) == "claude":
                raise SessionError("unavailable", "Claude cannot write down speech. Choose another model on the computer.")
            if getattr(inference, "mode", None) == "subscription":
                if not inference.subscription.ready:
                    raise SessionError("unavailable", "Sign in to the subscription on the computer to use speech.")
                return inference.subscription.transcribe_voice, capture_recipient(inference.subscription)
            prepare, cloud = getattr(inference, "prepare_cloud_credentials", None), getattr(inference, "cloud", None)
            if callable(prepare) and not getattr(inference, "cloud_has_api_key", False):
                prepare()
            ask = getattr(cloud, "transcribe_voice", None)
            if not callable(ask) or not getattr(inference, "cloud_has_api_key", False):
                raise SessionError("unavailable", "Connect OpenAI on the computer to use GPT Transcribe.")
            return ask, capture_recipient(cloud)
        ask, recipient = self._call(find)
        recognizer = GptTranscribeRecognizer(
            lambda wav, *, cancellation=None: ask(wav, cancellation=cancellation, beside_replies=True))
        try:
            recognizer.start_stream()
            recognizer.accept_audio(sound, rate, 1, "<i2")
            with bind_recipient(recipient):
                text = recognizer.finalize()
        except SpeechInputError as error:
            raise SessionError("unavailable", str(error)) from None
        if not text:
            raise SessionError("invalid", "No speech recognized.")
        return {"text": text}

    def open_voice(self, send, *, generation, thread_id=None, model=None):
        """Start Live with the sound of a client. send gets sound and states, from the application thread."""
        from app.session.voice import VoiceCall
        from app.voice.models import LIVE_MODELS

        def begin():
            self._check_start(generation, thread_id)
            if model not in LIVE_MODELS:
                raise SessionError("invalid", "Choose an available Live model.")
            view, loaded = self._threads.open_for_client(thread_id, talking=True)
            before, self._voice = self._voice, None
            if before is not None:
                before.end("Voice moved to another place.")
                loaded |= before.view is view and before.loaded
            call = self._voice = VoiceCall(view, send, self._voice_over, self)
            call.loaded = loaded
            try:
                call.start(view.service.voice_settings.current.model_copy(update={"model": model}))
            except Exception:
                call.end()
                raise
            return call
        return self._call(begin)

    def _voice_over(self, call):
        if self._voice is call:
            self._voice = None
        elif self._voice is not None and self._voice.view is call.view:
            return  # The next call uses the same thread.
        self._threads.leave_client_view(call.view, call.loaded)

    def choose(self, model, reasoning, *, generation, thread_id=None):
        """The provider's model and effort for the next message of a thread, and for the threads that are opened next.

        Like the selectors under the message box of the window. Another connection is only chosen there.
        """
        def act():
            self._check_start(generation, thread_id)
            view, window = self._threads.shared().get(thread_id), self._threads.owner.window
            inference = (view or window).service.inference
            mode = getattr(inference, "mode", None)
            catalog = self._catalog(view or window, mode)
            if catalog is None:
                raise SessionError("unavailable", "Choose a Cloud model on the computer first.")
            profile = next((profile for profile in catalog.profiles if profile.id == model), None)
            if profile is None or reasoning not in profile.supported_reasoning_efforts:
                raise SessionError("invalid", "This model or effort is not available.")
            if view is not None and (view.thread is not None or view._settings_busy or view._closing):
                raise SessionError("busy", "This can be changed when the task is done.")
            saved = catalog.reopened()
            self._saved_choices.pop(mode, None)
            if view is not None:
                view.choose_for_client(model, reasoning)
            # The view saves only what is new to it, and not the levels that other threads chose for their models.
            saved.select(model)
            saved.select_reasoning_effort(reasoning)
            self.sync()
            return {"model_id": model, "reasoning": reasoning}
        return self._call(act)

    def use_voice(self, call, action, *values):
        """Mute or hang up, on the application thread."""
        def act():
            if self._voice is call or action == "end":
                return getattr(call, action)(*values)
        return self._call(act)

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

    def _check_start(self, generation, thread_id):
        if generation != self.events.generation:
            raise SessionError("stale", "O.R.S.I. was restarted or unlocked again. Take a new snapshot.")
        if thread_id is not None and thread_id not in self._rows:
            raise SessionError("not_found", "This thread is unavailable.")

    def _start(self, text, request_id, generation, thread_id, *, asked=None, files=(), opened=None):
        self._check_start(generation, thread_id)
        asked = asked or (thread_id, text)
        if repeated := self._repeated(request_id, asked):
            return repeated
        view = self._threads.start_from_client(thread_id, text, files, opened=opened)
        turn = view.runtime.turn
        if files:
            self._sent_files[view] = files
        result = {"thread_id": view.service.store.session_id, "run_id": turn.run_id, "task_id": turn.task_id}
        return self._accepted(request_id, asked, result)

    def _later(self, action):
        try:
            self._call(action)
        except SessionError:
            pass  # Closing cleans up on its own.

    def _running(self, thread_id, run_id):
        view = self._threads.shared().get(thread_id)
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
        if self._voice is not None:
            self._voice.end("O.R.S.I. is locked or closing.")
        for reference, _ in self._uploads.values():
            self._discard(self._store, [reference])
        with self._lock:
            self._closed = True
            for future in self._waiting:
                future.cancel()
        self.events.close()
        for values in (self._rows, self._texts, self._expiry, self._started, self._guidance, self._pictures,
                       self._uploads, self._sent_files):
            values.clear()
