"""Profile-scoped thread admission, navigation and telemetry routing."""
from contextlib import contextmanager
import logging
from time import monotonic, time

from PySide6.QtCore import QObject, QEvent, QTimer, QSignalBlocker, Signal, Qt
from PySide6.QtWidgets import QInputDialog, QLineEdit, QMenu, QStackedWidget, QToolTip, QLabel

from app.conversation import THREAD_TITLE_MAX_CHARS
from app.inference.engine import InferenceUnavailable
from app.security.confidentiality import inference_scope, restricted_local
from app.session.events import SessionError
from app.session.access import WebAccess
from app.session.host import SessionHost, is_temporary
from app.session.server import WebServer
from app.state.storage import JsonStore
from app.conversation.titles import fit_title, navigation_title
from app.ui.observability import HostSampler, health, usage
from app.ui.thread_panels import Inspector, Navigation, ThreadRow, button, inspector_icon
from app.ui.theme_runtime import apply_theme_style
from app.ui.workstation import WorkstationRuntime

log = logging.getLogger(__name__)

_PLAN_SECONDS = 300  # Codex reports use during a run. Other use of the plan and a reset have to be asked for.
_PLAN_RESET_SECONDS = 30

_MENU_STYLE = """
QMenu {color:#dce2ee; background:#252830; border:1px solid #414550; padding:5px;}
QMenu::item {padding:6px 18px; border-radius:4px;}
QMenu::item:selected {background:#3e424d;}
QMenu::item:disabled {color:#777d8b;}
"""
_RENAME_STYLE = """
QInputDialog {background:#20242d;}
QLabel {color:#dce2ee; background:transparent; font-size:13px;}
QLineEdit {color:#eeeeef; background:#292d36; border:1px solid #4b505d; border-radius:6px; padding:6px;}
QLineEdit:focus {border:1px solid #91bfe0;}
QPushButton {color:#dce2ee; background:#243247; border:1px solid #40536d; border-radius:6px; padding:6px 14px;}
QPushButton:hover {background:#2d4059;}
QPushButton:focus {border:1px solid #91bfe0;}
"""


class ThreadOpenError(RuntimeError):
    """A reason the model may read and repeat to the user."""


def is_active(view):
    return view is not None and (view.runtime.turn is not None or view._visualization_band is not None)


def has_draft(view):
    return bool(not view.input.document().isEmpty() or view.attachment_tray.count
                or view.attachment_tray.is_processing or view.skill_picker.selected_name
                or view._dictation or view._voice_view_active or view.client_talking)


def blank_composer(view):
    if (view._closing or view.thread or view._settings_busy or is_active(view)
            or has_draft(view) or view.service.pending_task or view.service.store.has_processing_history):
        return False
    return view.service.store.thread_summary()["empty"]


def status(view, saved):
    if view:
        runtime = view.runtime
        if runtime.cancelling:
            return "Stopping"
        if runtime.pending_approval:
            return "Awaiting approval"
        if is_active(view):
            return "Running"
        if view.service.store.history_only:
            return "View only"
        if runtime.failed and saved != "cancelled":
            return "Failed"
    return {"idle": "Idle", "completed": "Completed", "cancelled": "Cancelled",
            "incomplete": "Incomplete", "interrupted": "Interrupted"}.get(saved, "Failed")


class ThreadCoordinator(QObject):
    """All membership and selection changes occur on the Qt event thread."""
    thread_named = Signal(str, str)
    thread_requested = Signal(object, object)

    def __init__(self, owner, preferences):
        super().__init__(owner)
        self.owner = owner
        self.preferences = preferences
        self.views = []
        # Keep the first MainWindow as the only native frame for this unlock.
        # Its chat root and the other thread views are ordinary stacked pages.
        self.frame = owner.window
        self.root = self.frame.service
        self.stack = QStackedWidget(self.frame)
        self.stack.addWidget(self.frame.takeCentralWidget())
        self.frame.setCentralWidget(self.stack)
        self.closed = self.switching = False
        self.starting = None
        self.thread_requested.connect(self._receive_request, Qt.ConnectionType.QueuedConnection)
        self.thread_named.connect(self._receive_title, Qt.ConnectionType.QueuedConnection)
        self.state = JsonStore(preferences.path.parent / "thread_view_v1.json")
        self.records = {}
        self.temporary = set()  # Conversations that nothing here may save.
        try:
            self.records = {item["session_id"]: item for item in self.root.store.thread_catalog()}
        except Exception:
            owner.window._attachment_notice("Some saved threads could not be listed.")
        try:
            settings = self.state.load({})
            if not isinstance(settings, dict) or any(not isinstance(settings.get(key, kind()), kind) for key, kind in
                    (("unread", list), ("open", list), ("pinned", list), ("elapsed", dict), ("names", dict))):
                raise ValueError
        except Exception:
            self.state = None
            settings = {}
        self.unread = {key for key in settings.get("unread", []) if isinstance(key, str) and key in self.records}
        self.pinned = list(dict.fromkeys(key for key in settings.get("pinned", []) if isinstance(key, str)))
        # Final run times of threads that still need the user: not opened yet, or asking a question.
        self.elapsed = {key: value for key, value in settings.get("elapsed", {}).items()
                        if type(value) is int and value >= 0}
        # Threads the user has not finished. History saved before this list existed stays finished.
        self.open = {key for key in settings.get("open", [*self.unread, *self.elapsed]) if isinstance(key, str)}
        # Names chosen while a run still owns the saved conversation; applied when it ends.
        self.names = {key: value for key, value in settings.get("names", {}).items()
                      if isinstance(value, str) and value.strip() and len(value) <= THREAD_TITLE_MAX_CHARS}
        self.visible = [settings.get(key, True) is True for key in ("threads", "inspector")]
        self.preferred = 0
        self.left = Navigation(owner.window)
        self.left.picked.connect(self.select)
        self.left.menu_requested.connect(self.show_menu)
        self.left.finish_requested.connect(lambda identity: self.set_finished(identity, True))
        self.resume = button("Resume checkpoint", "Continue this verified checkpoint")
        self.resume.clicked.connect(lambda: owner.window._resume_checkpoint_task())
        self.left.layout_box.insertWidget(1, self.resume)
        self.right = Inspector(owner.window, lambda: self.toggle(1, False), self.inspect)
        self.plan_asked = float("-inf")
        self.sampler = HostSampler(owner.manager.application_root)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.sample)
        self.clock.start(4000)
        self.sample()
        QTimer.singleShot(1000, self, self.sample)
        self.session = SessionHost(self)
        self.web = None
        if owner.manager.active and not restricted_local():
            self.web = WebServer(self.session, WebAccess(JsonStore(
                owner.manager.session.storage_path("state/web_access_v1.json"))))
        self._attach(owner.window)
        self._mount()
        if owner.manager.active:
            owner.manager.session.register(stop=self.stop, drain=self.web.drain if self.web else lambda: None)
        if self.web is not None:
            self.web.apply()

    def _attach(self, view):
        if view is not self.frame:
            if view.isWindow() or view.parentWidget() is not self.stack:
                view.setParent(self.stack, Qt.WindowType.Widget)
            self.stack.addWidget(view)
        self.views.append(view)
        view.threads = self
        if getattr(view.service, "titles", None) is not None:
            view.service.titles.thread_named = self.thread_named.emit
        view.runtime.admit = lambda: self.can_start(view, resume=True)
        view.runtime.changed.connect(lambda: self._changed(view))
        view.opened_by_thread = False
        access = view.thread_access = getattr(getattr(view.service, "agent_runtime", None), "thread_access", None)
        if access is not None:
            access.opener = lambda request: self.thread_requested.emit(view, request)
        view.runtime.turn_stopped.connect(lambda: self._turn_stopped(view))
        self.session.attach(view)
        view.settings_panel.web_controls.bind(self.web)
        view.sync_memory()
        view.temporary_control.bind(is_temporary(view), lambda: self.toggle_temporary(view))
        view._position_overlays()
        view.theme_controller.changed.connect(self.right.invalidate_background)
        view.new_session_button.clicked.disconnect(view.create_new_session)
        view.new_session_button.clicked.connect(self.new_thread)
        view.history_button.toggled.disconnect(view._toggle_history)
        view.history_button.setToolTip("Show or hide threads")
        view.history_button.toggled.connect(lambda checked: self.toggle(0, checked))
        view.inspect_button = button("", "Show or hide inspector")
        inspector_icon(view)
        view.theme_controller.changed.connect(lambda: inspector_icon(view))
        if getattr(view, "subscription_link", None) is not None:
            view.subscription_link.changed.connect(self.show_plan)
        view.input.textChanged.connect(lambda: self._draft_changed(view))
        view.attachment_tray.changed.connect(lambda: self._sources_changed(view))
        view.notification_toggle.toggled.connect(self.sync_notifications)
        view.gui_language_changed.connect(self.sync_language)
        view.inspect_button.setObjectName("topBarButton")
        view.inspect_button.setFixedSize(view.history_button.size())
        view.inspect_button.setCheckable(True)
        view.inspect_button.toggled.connect(lambda checked: self.toggle(1, checked))
        controls = view.app_controls.layout()
        view.app_controls_separator.hide()
        view.history_controls_separator.hide()
        controls.setSpacing(0)
        view.thread_brand = QLabel("O.R.S.I.")
        controls.insertWidget(0, view.thread_brand, 1)
        apply_theme_style(view.thread_brand, "QLabel {background:transparent; color:#c6cbd5; font-family:Saira; font-size:23px;}")
        controls.addWidget(view.inspect_button)
        view.new_session_button.setAccessibleName("New thread")
        view.new_session_button.setToolTip("New thread in this workspace")
        view.installEventFilter(self)

    def _receive_title(self, identity, title):
        if self.closed:
            return
        # A workspace change may have archived the originating conversation
        # while its name was being generated. Refresh live stores last so a
        # newer manual rename wins over any queued notification.
        record = self.records.get(identity)
        if record and not record["named"]:
            self.records[identity] = dict(record, title=title, named=True)
        self.refresh()

    def _draft_changed(self, view):
        if self.closed or view._closing or self.switching:
            return
        record = self.records.get(view.service.store.session_id)
        if record and record["empty"] and has_draft(view) != view._listed_draft:
            self.refresh()

    def _sources_changed(self, view):
        self._draft_changed(view)
        if not self.closed and self.owner.window is view and not view._closing:
            self.metrics()

    def _mount(self):
        QToolTip.hideText()
        view = self.owner.window
        view.workspace_layout.insertWidget(0, self.left)
        view.workspace_layout.addWidget(self.right, 0, Qt.AlignmentFlag.AlignTop)
        self.right.invalidate_background()
        self.fit()
        self.read_current()

    def eventFilter(self, watched, event):
        if not self.closed and event.type() == QEvent.Type.Resize and watched is self.owner.window:
            self.fit()
        return False

    def toggle(self, index, enabled):
        if self.closed:
            return
        self.visible[index] = enabled
        self.preferred = index
        self.fit()
        self.save()
        if index and enabled:
            self.inspect()

    def fit(self):
        view = self.owner.window
        shown = self.visible.copy()
        if all(shown) and view.width() < 1150:
            shown[1 - self.preferred] = False
        view.thread_brand.setVisible(shown[0])
        view.app_controls.setFixedHeight(42 if shown[0] else view.history_button.height())
        view.app_controls.setFixedWidth(self.left.width() - 16 if shown[0] else 4 * view.history_button.width())
        for rail, control, enabled in zip((self.left, self.right),
                (view.history_button, view.inspect_button), shown):
            with QSignalBlocker(control):
                control.setChecked(enabled)
            rail.setVisible(enabled)

    def save(self):
        if self.state and not self.closed:
            self._note_temporary()
            try:
                self.state.save(dict(threads=self.visible[0], inspector=self.visible[1],
                                     unread=sorted(self.unread - self.temporary), open=sorted(self.open - self.temporary),
                                     pinned=self.pinned, names=self.names, elapsed={
                                         key: value for key, value in self.elapsed.items() if key not in self.temporary}))
            except Exception:
                self.owner.window._attachment_notice("Thread view preferences could not be saved.")

    def _note_temporary(self):
        """Remember these for the whole unlock: a chat can take another identity, and rows outlive views."""
        self.temporary.update(key for key, view in self._live().items() if is_temporary(view))

    def shared(self):
        """The loaded threads that other clients may know about."""
        return {key: view for key, view in self._live().items() if not is_temporary(view)}

    def _live(self):
        return {view.service.store.session_id: view for view in self.views}

    @property
    def active(self):
        return sum(is_active(view) for view in self.views)

    def siblings_busy(self, view):
        return any(other is not view and (other.thread is not None or other._settings_busy
                   or other.attachment_tray.thread is not None or other.skill_settings_page.thread is not None)
                   for other in self.views)

    def can_start(self, view, resume=False):
        if (self.closed or view is not self.owner.window and view is not self.starting
                or self.switching or view._closing):
            return False
        if view.service.store.history_only:
            view._attachment_notice("Saved voice tasks are view only. Start a new thread.")
        elif not resume and view.service.pending_task is not None:
            view._attachment_notice("Resume this checkpoint from Threads or start a new thread.")
        else:
            return True
        return False

    def sync_review(self, required):
        self.right.show_values({"Review": "Manual" if required else "Automatic"})
        for view in self.views:
            view._tool_approval_required = required
            with QSignalBlocker(view.tool_approval_toggle):
                view.tool_approval_toggle.setChecked(required)
            if view.thread is None:
                view.activity.set_activity(view._ready_status())
        self.session.sync()

    def sync_notifications(self, enabled):
        for view in self.views:
            view.notifications.enabled = enabled
            with QSignalBlocker(view.notification_toggle):
                view.notification_toggle.setChecked(enabled)

    def sync_language(self, code):
        for view in self.views:
            view.gui_language_settings.code = code
            view._sync_gui_language_selector()

    def sync_web_search(self, enabled):
        for view in self.views:
            with QSignalBlocker(view.web_search_toggle):
                view.web_search_toggle.setChecked(enabled)
            view._update_context_window()

    def sync_memory(self):
        for view in self.views:
            view.sync_memory()

    def set_remembered(self, identity, remembered):
        """Choose whether one thread takes part in memory, in both directions."""
        if self.closed or identity not in self.records:
            return
        try:
            self.root.memory.exclude(identity, not remembered)
        except Exception as error:
            log.warning("Thread memory choice failed (%s).", type(error).__name__)
            self.owner.window._attachment_notice("That choice could not be saved.")

    def new_thread(self):
        self.left.search.clear()
        self.select(None)

    def release_current(self):
        """Release an idle secondary view. Its canonical history remains selectable."""
        view = self.owner.window
        if self.closed or view is self.views[0] or view.thread or view._closing:
            return
        if (view.attachment_tray.count or view.input.toPlainText().strip() or view._voice_view_active
                or view.client_talking or view._dictation or view._settings_busy or view.skill_settings_page.thread
                or view.attachment_tray.thread):
            view._attachment_notice("Finish work and clear the draft before closing this thread.")
            return
        self.select(self.root.store.session_id)
        if view is self.owner.window or self.closed:
            return
        self._release(view)

    def _release(self, view):
        view.shutdown_completed.connect(lambda: self._released(view))
        view.close()

    def _released(self, view):
        if self.closed:
            return
        if view._shutdown_failed:
            self.owner.shutdown_failed = True
            self.owner.window._attachment_notice("Thread shutdown failed. Restart before reopening it.")
            return
        store = view.service.store
        if self.owner.manager.active:
            self.owner.manager.session.open_conversations.discard(store)
            view.unregister_profile()
        view.service.clear_for_profile()
        store.forget_protected_state()
        if is_temporary(view):
            view.service.temporary.lock()  # Nothing of it is left after this.
        self.views.remove(view)
        view.deleteLater()
        self.reload_catalog()
        self.refresh()

    def toggle_temporary(self, view):
        """Turn a chat that was not started yet into one that is never saved, or back."""
        if self.closed or view is not self.owner.window:
            return
        written = "" if view.attachment_tray.count else view.input.toPlainText()
        self.select(None, temporary=not is_temporary(view))
        opened = self.owner.window
        if opened is not view and written.strip() and opened.input.document().isEmpty():
            view.input.clear()
            opened.input.setPlainText(written)

    def end_temporary(self, identity):
        """Erase a temporary chat now instead of at the next lock."""
        view = self._live().get(identity)
        if self.closed or view is None or not is_temporary(view) or view._closing:
            return
        if (is_active(view) or view.thread or view._settings_busy or view._voice_view_active or view._dictation
                or view.attachment_tray.thread or view.skill_settings_page.thread):
            self.owner.window._attachment_notice("Stop what this chat is doing before ending it.")
            return
        if view is self.owner.window:
            self.select(None)
            if view is self.owner.window:
                return
        self._release(view)

    def saved_title(self, identity):
        """The name the list shows for a saved thread, or None if it is gone."""
        record = self.records.get(identity)
        return None if record is None else self.names.get(identity) or navigation_title(record)

    def show_source(self, identity):
        """Open the thread that a remembered fact came from."""
        self.owner.window.settings_panel.hide()
        self.select(identity)

    def select(self, identity, *, temporary=False):
        old = self.owner.window
        if self.closed or self.switching or self.owner._transitioning or old._closing:
            return
        if old._settings_busy or old.settings_panel.isVisible():
            old._attachment_notice("Finish settings before changing threads.")
            return
        if identity == old.service.store.session_id:
            return
        if identity is None:
            if blank_composer(old) and is_temporary(old) is temporary:
                old.input.setFocus()
                return
            # Reuse a hidden blank only within the same workspace and recipient.
            for candidate in self.views:
                if (candidate is not old and is_temporary(candidate) is temporary and blank_composer(candidate)
                        and candidate.service.selected_directory == old.service.selected_directory
                        and candidate.composer_model_selector.currentData() == old.composer_model_selector.currentData()
                        and inference_scope(candidate.inference) == inference_scope(old.inference)):
                    identity = candidate.service.store.session_id
                    break
        self.switching = True
        try:
            view = self._live().get(identity)
            if view and view._closing:
                raise RuntimeError("Thread is still closing.")
            if view is None:
                service, host, error, inference = self._open_service(
                    identity, temporary=temporary, like=old if identity is None else None)
                if identity is None and old.service.selected_directory:
                    try:
                        service.select_directory(old.service.selected_directory, keep_pending_chat=True)
                    except (OSError, ValueError, RuntimeError):
                        old._attachment_notice("The previous folder is unavailable.")
                view = self._add_view(service, host, error, inference)
            self.owner._flush_preferences()
            theme = old.theme_controller
            target = view.theme_controller
            if target.current.identity != theme.current.identity:
                target.select(theme.current.identity, persist=False)
            if target.font_identity != theme.font_identity:
                target.select_font(theme.font_identity, persist=False)
            if view.motion_controller.snapshot() != old.motion_controller.snapshot():
                view.motion_controller.use_policy(old.motion_controller.snapshot())
            old.suspend_input()
            self.owner.window, self.owner.runtime = view, view.runtime
            self.stack.setCurrentWidget(self.frame._root if view is self.frame else view)
            view.window_controls.refresh()
            self._mount()
            (view._approval_panel if view._approval_panel is not None else view.input).setFocus()
        except Exception as error:
            log.warning("Thread selection failed (%s).", type(error).__name__)
            self.left.signature = None
            self.refresh()
            self.owner.window._attachment_notice("Could not open that thread. Saved history was preserved.")
        finally:
            self.switching = False

    def _open_service(self, identity=None, *, temporary=False, like=None):
        """Load a thread. A new one goes to the same recipient as the view it is like, not to the default."""
        service, host, error, inference = self.root.open_thread(identity, **({"temporary": True} if temporary else {}))
        if service is None:
            if inference:
                inference.close()
            raise RuntimeError
        mode = getattr(like.service.inference, "mode", None) if like is not None else None
        if mode is not None and mode != getattr(service.inference, "mode", None):
            try:
                service.inference.restore_thread_mode(mode)
            except Exception:
                self._discard(WorkstationRuntime(service, inference))
                raise
        return service, host, error, inference

    def _discard(self, runtime):
        runtime.revoke()
        runtime.shutdown()
        if self.owner.manager.active:
            self.owner.manager.session.open_conversations.discard(runtime.service.store)

    def _add_view(self, service, host, error, inference):
        current = self.owner.window
        runtime = WorkstationRuntime(service, inference)
        try:
            view = self.owner.make_view(runtime, host, error, self.preferences,
                                        old=current, legacy=current._owns_legacy)
        except Exception:
            self._discard(runtime)
            raise
        self._attach(view)
        return view

    def _receive_request(self, parent, request):
        if not request.claim():
            return  # The asking turn stopped or gave up waiting.
        try:
            identity, started = self._open_beside(parent, request.title, request.instructions)
        except ThreadOpenError as error:
            request.finish(error=str(error))
        except Exception as error:
            log.warning("Opening a requested thread failed (%s).", type(error).__name__)
            request.finish(error="The new thread could not be opened.")
        else:
            request.finish(identity, started=started)

    def _open_beside(self, parent, title, instructions):
        """Start a thread for parent's task. The user's current view keeps its place."""
        if self.closed or self.switching or self.owner._transitioning or parent._closing:
            raise ThreadOpenError("The app is changing views or closing, so the thread was not opened.")
        if is_temporary(parent):
            raise ThreadOpenError("This is a temporary chat, and a new thread would be saved. The user can open one.")
        from app.conversation.orchestrator import source_selection
        try:
            source_selection(instructions, ())
        except ValueError:
            raise ThreadOpenError("The instructions restrict which sources to use, and a new thread has no attached "
                                  "sources. Reword them without that restriction.") from None
        view = self._add_like(parent)
        identity = view.service.store.session_id
        view.input.setPlainText(instructions)
        if view.startup_error or not self._same_recipient(parent, view):
            # Only the user may enter a key or choose another recipient. Leave a draft for them.
            self.refresh()
            return identity, False
        view.service.store.rename_session(identity, fit_title(" ".join(title.split())))
        view.opened_by_thread = True
        if view.thread_access is not None:
            view.thread_access.delegated_turn = True
        self.starting = view
        try:
            started = view.submit(first_send=True) is True
        finally:
            self.starting = None
        if not started and view.thread_access is not None:
            view.thread_access.delegated_turn = False
        self.refresh()
        return identity, started

    def _add_like(self, parent):
        """Load a new thread with the folder and model connection of another one."""
        unavailable = "This workspace folder or model connection is unavailable to a new thread."
        try:
            service, host, error, inference = self._open_service(like=parent)
        except InferenceUnavailable as failure:
            raise ThreadOpenError(unavailable) from failure
        try:
            if parent.service.selected_directory:
                service.select_directory(parent.service.selected_directory, keep_pending_chat=True)
        except Exception as failure:
            self._discard(WorkstationRuntime(service, inference))
            raise ThreadOpenError(unavailable) from failure
        return self._add_view(service, host, error, inference)

    def open_for_client(self, identity, *, talking=False):
        """The view another client asked for, and whether it was loaded for it."""
        if self.closed or self.switching or self.starting is not None or self.owner._transitioning:
            raise SessionError("busy", "O.R.S.I. is changing views. Try again.")
        if identity in self.temporary:
            raise SessionError("not_found", "This thread is unavailable.")
        view, loaded = self._live().get(identity), False
        if view is None:
            try:
                view = self._add_like(self.owner.window) if identity is None else self._add_view(
                    *self._open_service(identity))
            except ThreadOpenError as error:
                raise SessionError("unavailable", str(error)) from error
            loaded = True
        try:
            self._check_client_start(view, talking=talking)
        except Exception:
            if loaded:
                self._release(view)
            raise
        return view, loaded

    @contextmanager
    def starting_for_client(self, view):
        """Admit one turn in a view that the user is not looking at."""
        self.starting = view
        try:
            yield
        finally:
            self.starting = None

    def leave_client_view(self, view, loaded):
        """Unload what was only opened for another client, once nothing in it needs the view."""
        if self.closed or view not in self.views or view._closing:
            return
        view.opened_by_thread |= loaded
        if loaded and view is not self.owner.window and blank_composer(view):
            self._release(view)
        elif view.opened_by_thread:
            self._release_finished(view)
        self.refresh()

    def start_from_client(self, identity, text, files=(), *, opened=None):
        """Start a turn for another client. The user's current view and drafts keep their place."""
        view, loaded = opened or self.open_for_client(identity)
        try:
            self._check_client_start(view)
            self._check_client_files(view, text, files)
            with self.starting_for_client(view):
                if view.submit(request=text, request_files=files) is not True or view.runtime.turn is None:
                    raise SessionError("busy", "This thread can't take a message right now.")
        except Exception:
            if loaded:
                self._release(view)
            raise
        # Unload it again after a clean finish, like any other thread opened in the background.
        view.opened_by_thread |= loaded
        self.refresh()
        return view

    @staticmethod
    def _check_client_files(view, text, files):
        """Say what the message box here would say about files and the sources a message names."""
        from app.conversation.orchestrator import source_selection
        try:
            _, submitted_only = source_selection(text, files)
            if files:
                view.service._admit_attachments(files, include_history=not submitted_only)
        except ValueError as error:
            raise SessionError("invalid", str(error)) from None

    @staticmethod
    def _check_client_start(view, *, talking=False):
        """Refuse whatever would need an answer at the computer."""
        if view.startup_error:
            raise SessionError("unavailable", "This thread could not be opened on the desktop.")
        if view.service.store.history_only:
            raise SessionError("unavailable", "Saved voice tasks are view only. Start a new thread.")
        if view.service.pending_task is not None:
            raise SessionError("busy", "This thread has a checkpoint. Resume it on the desktop.")
        if view._voice_view_active or view._dictation:
            raise SessionError("busy", "This thread is using voice on the computer.")
        # What is asked by voice waits for the work that a thread already does.
        if view._closing or not talking and (view.thread is not None or is_active(view)):
            raise SessionError("busy", "This thread is still working.")
        inference = view.service.inference
        if talking and view._live_backend() is None:
            raise SessionError("unavailable", "Voice needs an OpenAI Cloud or subscription model. Choose one on the computer.")
        if getattr(inference, "mode", None) == "cloud":
            prepare = getattr(inference, "prepare_cloud_credentials", None)
            if callable(prepare):
                prepare()
            if restricted_local() or not inference.cloud_has_api_key:
                raise SessionError("unavailable", "Connect the Cloud model on the desktop first.")
        elif getattr(inference, "mode", None) == "subscription" and (restricted_local() or not inference.subscription.ready):
            raise SessionError("unavailable", "Sign in to the subscription on the desktop first.")

    @staticmethod
    def _same_recipient(parent, view):
        inference = view.service.inference
        if getattr(inference, "mode", None) == "cloud":
            prepare = getattr(inference, "prepare_cloud_credentials", None)
            if callable(prepare):
                prepare()
            if not inference.cloud_has_api_key:
                return False
        elif getattr(inference, "mode", None) == "subscription" and not inference.subscription.ready:
            return False
        return inference_scope(parent.service.inference) == inference_scope(inference)

    def _turn_stopped(self, view):
        if view.thread_access is not None:
            view.thread_access.delegated_turn = False
        if view.opened_by_thread:
            QTimer.singleShot(0, self, lambda: self._release_finished(view))

    def _release_finished(self, view):
        """Unload a completed background view, so any number of threads can follow it."""
        if (self.closed or view not in self.views or view is self.owner.window or view._closing or view.thread
                or is_active(view) or view.runtime.failed or has_draft(view) or view._settings_busy
                or view.attachment_tray.thread or view.skill_settings_page.thread or view.service.pending_task
                or view.service.turn_status != "completed"
                or getattr(view.service.agent_runtime, "holds_processes", False)):
            return
        self._release(view)

    def read_current(self):
        if self.closed:
            return
        current = self.owner.window.service.store.session_id
        if current in self.unread:
            self.unread.remove(current)
            self.save()
        self.refresh()

    def show_menu(self, identity, position):
        record = self.records.get(identity)
        if self.closed or record is None:
            return
        menu = QMenu(self.left)
        apply_theme_style(menu, _MENU_STYLE)
        if identity in self.temporary:
            end = menu.addAction("End and erase")
            end.triggered.connect(lambda: self.end_temporary(identity))
            end.setEnabled(not is_active(self._live().get(identity)))
            menu.aboutToHide.connect(menu.deleteLater)
            menu.popup(position)
            return
        rename = menu.addAction("Rename")
        rename.triggered.connect(lambda: self.ask_name(identity))
        pin = menu.addAction("Unpin" if identity in self.pinned else "Pin")
        pin.triggered.connect(lambda: self.toggle_pin(identity))
        finished = identity not in self.open
        finish = menu.addAction("Move to active" if finished else "Finish")
        finish.triggered.connect(lambda: self.set_finished(identity, not finished))
        for action in (rename, pin, finish):
            action.setEnabled(not record["empty"])  # An unsent draft has no saved thread yet.
        memory = getattr(self.root, "memory", None)
        if memory is not None and memory.settings.enabled:
            excluded = identity in memory.settings.excluded
            remember = menu.addAction("Use in memory" if excluded else "Keep out of memory")
            remember.triggered.connect(lambda: self.set_remembered(identity, excluded))
        if is_active(self._live().get(identity)):
            finish.setEnabled(False)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(position)

    def toggle_pin(self, identity):
        if self.closed or identity not in self.records:
            return
        if identity in self.pinned:
            self.pinned.remove(identity)
        else:
            self.pinned.append(identity)
        self.save()
        self.left.note_input()
        self.refresh()

    def set_finished(self, identity, finished):
        """Only the user finishes a thread. New work in it makes it active again."""
        if self.closed or identity not in self.records or is_active(self._live().get(identity)):
            return
        if finished:
            self.open.discard(identity)
            self.unread.discard(identity)
        else:
            self.open.add(identity)
        self.save()
        self.refresh()

    def ask_name(self, identity):
        if self.closed or identity not in self.records:
            return
        dialog = QInputDialog(self.owner.window)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setInputMode(QInputDialog.InputMode.TextInput)
        dialog.setWindowTitle("Rename thread")
        apply_theme_style(dialog, _RENAME_STYLE)
        dialog.setLabelText(f"Thread name (up to {THREAD_TITLE_MAX_CHARS} characters)")
        dialog.setOkButtonText("Rename")
        dialog.setTextValue(self.names.get(identity) or navigation_title(self.records[identity]))
        dialog.findChild(QLineEdit).setMaxLength(THREAD_TITLE_MAX_CHARS)
        dialog.textValueSelected.connect(lambda title: self.rename(identity, title))
        dialog.open()

    def rename(self, identity, title):
        title = " ".join(title.split())[:THREAD_TITLE_MAX_CHARS].strip()
        if self.closed or not title or identity not in self.records:
            return
        self.names[identity] = title
        self.save()
        self.refresh()

    def _apply_names(self, live):
        """Save chosen names once no run or checkpoint owns the conversation."""
        failed = False
        for identity, title in list(self.names.items()):
            view = live.get(identity)
            if view and (view.thread is not None or is_active(view) or view.service.pending_task is not None):
                continue
            store = view.service.store if view else self.root.store
            try:
                saved = store.rename_session(identity, title)
            except Exception as error:
                log.warning("Thread rename failed (%s).", type(error).__name__)
                saved = False
            del self.names[identity]
            self.save()
            if saved and identity in self.records:
                self.records[identity] = dict(self.records[identity], title=title, named=True)
            failed |= not saved
        if failed:
            self.owner.window._attachment_notice("That thread could not be renamed. Its history was preserved.")

    def _changed(self, view):
        if self.closed:
            return
        if view is not self.owner.window or self.owner._detached:
            if view.runtime.pending_approval or view.runtime.turn is None:
                self.unread.add(view.service.store.session_id)
                self.save()
        self.refresh()

    def refresh(self):
        if self.closed:
            return
        current = self.owner.window
        selected = current.service.store.session_id
        live = self._live()
        self._note_temporary()
        if any(getattr(view, "_listed_thread", None) not in (None, view.service.store.session_id)
               for view in self.views):
            self.reload_catalog()
        self._apply_names(live)
        saved = dict(self.elapsed), set(self.open)
        for key, started in self.left.running.items():
            view = live.get(key)
            if not is_active(view):
                self.elapsed[key] = int(monotonic() - started)
                if view and (view is not current or self.owner._detached):
                    self.unread.add(key)
        for view in self.views:
            item = view.service.store.thread_summary()
            preview = getattr(getattr(view.service, "titles", None), "preview", None)
            if not item["named"] and preview and preview[0] == item["session_id"]:
                item["preview"] = preview[1]
            previous = getattr(view, "_listed_thread", None)
            if previous and previous != item["session_id"]:
                view.runtime.failed = False
            view._listed_thread = item["session_id"]
            view._listed_draft = item["empty"] and has_draft(view)
            self.records[item["session_id"]] = item
            if is_active(view):
                self.open.add(item["session_id"])
        self.open |= self.unread
        self.elapsed = {key: value for key, value in self.elapsed.items() if not is_active(live.get(key))
                        and (key in self.unread or self.records.get(key, {}).get("question"))}
        if (self.elapsed, self.open) != saved:
            self.save()
        groups = {"Pinned": [], "Active": [], "Finished": []}
        for record in sorted(self.records.values(), key=lambda row: (row["activity_at"], row["session_id"]), reverse=True):
            key = record["session_id"]
            view = live.get(key)
            state = status(view, record["status"])
            if state == "Idle" and record["empty"]:
                if not view or not view._listed_draft:
                    continue
                state = "Draft"
            elif state == "Completed" and record["question"]:
                state = "Question"
            active, unread, pinned = is_active(view), key in self.unread and state != "Draft", key in self.pinned
            unfinished = key in self.open or state == "Draft"
            waiting = unread or unfinished and state == "Question"
            section = "Pinned" if pinned else "Active" if unfinished else "Finished"
            # An unused thread goes to whoever is chosen now. After that it stays with who answered in it.
            provider = (view.inference.mode if view and view.inference is not None
                        and not view.service.store.has_processing_history else record.get("provider"))
            groups[section].append(ThreadRow(key, self.names.get(key) or navigation_title(record), state, unread,
                                             record["directory"], active, pinned,
                                             self.elapsed.get(key) if waiting else None, unfinished,
                                             key in self.temporary, provider))
        groups["Pinned"].sort(key=lambda row: self.pinned.index(row.identity))
        self.left.populate(list(groups.items()), selected)
        self.resume.setVisible(current.service.pending_task is not None)
        self.right.show_values({"Active": str(self.active), "Runtime": health(self.views)})
        self.right.show_values({"Review": "Manual" if current._tool_approval_required else "Automatic"})
        self.metrics()
        self.show_plan()
        self.session.sync()

    def reload_catalog(self):
        if not self.closed:
            self.records = {row["session_id"]: row for row in self.root.store.thread_catalog()}
            for keys in (self.unread, self.open):
                keys.intersection_update(self.records.keys() | self._live().keys())
            self.save()

    def sample(self):
        if not self.closed:
            cpu, ram, disk = self.sampler.sample()
            self.right.show_values({"CPU": cpu, "RAM": ram, "Storage": disk})
            self.show_plan()
            self._ask_plan()

    def _plan_link(self):
        """The subscription of the thread in view, while it is the one in use."""
        view = self.owner.window
        link = getattr(view, "subscription_link", None)
        return link if (link is not None and getattr(view.inference, "mode", None) == "subscription"
                        and link.account.signed_in) else None

    def show_plan(self):
        if self.closed:
            return
        link = self._plan_link()
        usage = link.account.usage if link else None
        self.right.show_plan(usage.windows if usage else ())

    def _ask_plan(self):
        """Keep the shown numbers current. Reading them costs nothing from the plan."""
        link = self._plan_link()
        if link is None or self.right.isHidden():
            return
        usage = link.account.usage
        reset = usage is None or any(window.resets_at and window.resets_at <= time() for window in usage.windows)
        if monotonic() - self.plan_asked >= (_PLAN_RESET_SECONDS if reset else _PLAN_SECONDS):
            self.plan_asked = monotonic()
            link.refresh()

    def metrics(self):
        view = self.owner.window
        store = view.service.store
        _, cache = usage(store)
        sources = ["Draft · " + ref.name for ref in view.attachment_tray.references]
        sources.extend(store.thread_sources())
        self.right.show_values({"Cache hits": cache,
            "Sources": "\n".join(sources[:6]) or "None recorded"})

    def inspect(self):
        if self.closed:
            return
        self.metrics()
        self.plan_asked = float("-inf")
        self.sample()

    def stop(self):
        if self.closed:
            return
        self.closed = True
        if self.web is not None:
            self.web.stop()
        self.session.close()
        QToolTip.hideText()
        self.clock.stop()
        self.left.clear()
        self.right.show_values(dict.fromkeys(self.right.fields, ""))
        self.right.show_plan(())
        self.records.clear()
        self.unread.clear()
        self.open.clear()
        self.pinned.clear()
        self.elapsed.clear()
        self.names.clear()
        self.temporary.clear()

    def close_all(self, closing):
        self.stop()
        for view in self.views:
            if view is not closing:
                view.close()

    def release_siblings(self, current):
        self.stop()
        for view in self.views:
            if view is current:
                continue
            if view._close_worker is not None:
                view._close_worker.join(timeout=30)
                self.owner.shutdown_failed |= view._shutdown_failed or view._close_worker.is_alive()
            elif view._owns_legacy:
                view._stop_profile_view()
                view.runtime.shutdown()
                view._drain_profile_view()
                credentials = getattr(view.inference, "credential_provider", None)
                if credentials and getattr(credentials.session, "ephemeral", False):
                    credentials.session.lock()
                view._clear_profile_view()
                view._owns_legacy = False
