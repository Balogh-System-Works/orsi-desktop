"""Own windows and profile lifetimes; selected locked profiles never compose personal consumers."""
from app.ui.localization import ui_text

import logging
from time import monotonic

from PySide6.QtCore import QEasingCurve, QEvent, QObject, Qt, QThread, QTimer, Signal, Slot

from app.runtime.cancellation import CancellationSource, TaskCancelled
from app.state.storage import JsonStore
from app.ui.main_window import MainWindow
from app.ui.workstation import WorkstationRuntime
from app.ui.motion_runtime import MotionVariantAnimation
from app.ui.personal_profile import PersonalProfilePage, restore_dialog
from app.ui.profile_loading import ProfileLoadingCover, ProfileLoadingWindow
from app.ui.profile_login import ProfileLoginPanel
from app.ui.login_appearance import LoginAppearance
from app.settings.gui_language import LoginLanguage
from app.ui.localization import language_runtime
from app.vault.profiles import ProfileManager, public_error


class ProfileUnlockWorker(QThread):
    authenticated = Signal()

    def __init__(self, unlock, parent):
        super().__init__(parent)
        self.unlock = unlock
        self.cancellation = CancellationSource()
        self.error = None

    def run(self):
        try:
            self.unlock(self.authenticated.emit, self.cancellation.token.raise_if_cancelled)
        except TaskCancelled:
            pass
        except Exception as error:
            self.error = public_error(error)
        finally:
            self.unlock = None  # Release the submitted credential closure.


class ProfileApplication(QObject):
    def __init__(self, application, application_root, builder, *, manager=None, initial_session=None,
                 legacy_logging=None, window_factory=None, initial_geometry=None, initial_cover=None,
                 persistent=False):
        super().__init__(application)
        self.application, self.builder = application, builder
        self.manager = manager or ProfileManager(application_root)
        self.login_appearance = LoginAppearance(self.manager.bootstrap.path.parent / "login_appearance_v1.json")
        self.login_language = LoginLanguage(self.manager.bootstrap.path.parent / "login_language_v1.json")
        self.legacy_logging = legacy_logging
        self.window_factory = window_factory or MainWindow
        self.initial_geometry = initial_geometry
        self.initial_cover = initial_cover
        self.runtime = None
        self.threads = None
        self.tray = None
        self._persistent = persistent
        self._detached = False
        self._quit_requested = False
        self.window = None
        self._retired = []
        self._transitioning = False
        self._legacy_pending = None
        self._legacy_selected = False
        self._shutting_down = False
        self._unlock_worker = None
        self._unlock_cover = None
        self._unlock_animation = None
        self._unlock_waiting = False
        self._close_after_unlock = False
        self.shutdown_failed = False
        self.last_activity = monotonic()
        self.idle_timer = QTimer(self)
        self.idle_timer.setInterval(5000)
        self.idle_timer.timeout.connect(self.check_idle)
        application.installEventFilter(self)
        application.aboutToQuit.connect(self.shutdown)
        if initial_session is not None:
            from app.vault.profiles import ProfileLocator
            backend = initial_session._vault
            self.manager.session = initial_session
            self.manager.locator = ProfileLocator(backend.root, "local", initial_session.encrypted,
                                                  backend._header["profile_id"])
            self.manager.known_roots.add(backend.root)

    def start(self):
        if self._persistent and self.application.platformName() == "windows":
            from app.ui.workstation_tray import WorkstationTray
            tray = WorkstationTray(self.manager.application_root, self.activate, self.request_quit)
            if tray.install():
                self.enable_tray(tray)
            else:
                tray.shutdown()
                tray.deleteLater()
                logging.getLogger(__name__).warning("System tray unavailable. Window close will exit.")
        if (self.manager.locator is not None and not self.manager.encrypted and not self.manager.active
                and not self.manager.deletion_pending):
            try:
                self.manager.unlock()
            except Exception as error:
                self.render(public_error(error))
                return
        self.render()

    def enable_tray(self, tray):
        self.tray = tray
        self._quit_on_close = self.application.quitOnLastWindowClosed()
        self.application.setQuitOnLastWindowClosed(False)

    @Slot()
    def request_quit(self):
        if self._quit_requested or self._shutting_down:
            return
        if self._transitioning and self._unlock_worker is None:
            # A cover can run a nested event loop during profile replacement.
            QTimer.singleShot(100, self, self.request_quit)
            return
        self._quit_requested = True
        self.idle_timer.stop()
        if self.window is not None:
            self.window.close()
        else:
            self.application.quit()

    @Slot()
    def _shutdown_completed(self):
        if self.threads and self._quit_requested:
            if all(view._close_complete for view in self.threads.views):
                self.application.quit()
        elif self.sender() is self.window and self._quit_requested:
            self.application.quit()

    def _flush_preferences(self):
        window = self.window
        if window is not None and window._greeting_save_timer.isActive():
            window._greeting_save_timer.stop()
            window._save_greeting_message()

    def _release_legacy(self):
        window = self._legacy_pending or self.window
        if window is None or not getattr(window, "_owns_legacy", False):
            return
        # Before any new selection, stop legacy work too; it cannot complete into
        # a newly selected profile. Keep undrained Qt workers alive for a retry.
        self._legacy_pending = window
        if self.threads:
            self.threads.release_siblings(window)
        window._stop_profile_view()
        shutdown = getattr(window.service, "shutdown", None)
        if callable(shutdown):
            shutdown()
        window._drain_profile_view()
        close = getattr(window.inference, "close", None)
        if callable(close):
            close()
        credentials = getattr(window.inference, "credential_provider", None)
        if credentials is not None and getattr(credentials.session, "ephemeral", False):
            credentials.session.lock()
        window._clear_profile_view()
        window._owns_legacy = False
        self._legacy_pending = None

    def transition(self, action, *, renew=False, success=""):
        if self._transitioning or self._shutting_down or self._quit_requested:
            return
        self._transitioning = True
        self.idle_timer.stop()
        message = ""
        rebuild = True
        from_login = self.window is not None and getattr(self.window, "login_panel", None) is not None
        try:
            self._flush_preferences()
            self._release_legacy()
            if renew:
                self.manager.renew()
            result = action()
            message = success
            if action == self.manager.use_legacy:
                self._legacy_selected = True
            elif self.manager.active:
                self._legacy_selected = False
            if renew:
                from app.vault.migration import CredentialCleanup, CredentialImportResult
                if isinstance(result, CredentialImportResult):
                    message = ui_text({
                        CredentialCleanup.KEPT: 'Credential imported and verified. The plaintext original was kept.',
                        CredentialCleanup.REMOVED: 'Credential imported and verified. The field was removed from its source.',
                        CredentialCleanup.FAILED: 'Credential imported and verified. The plaintext field remains in the source. Review retained credential imports to retry.',
                        CredentialCleanup.UNCONFIRMED: 'Credential imported and verified. Cleanup could not confirm removal of the plaintext field. Review retained credential imports to retry.',
                    }[result.cleanup])
                else:
                    message = ui_text('Import completed and verified. Originals remain outside the profile; review them before choosing cleanup.')
        except Exception as error:
            message = public_error(error)
            if (self.manager.active and self.window is not None
                    and getattr(self.window, "_profile_session", None) is self.manager.session
                    and not getattr(self.window, "_closing", False)):
                # Admission failed before changing authority. Keep the one
                # existing consumer instead of binding a second set to it.
                self.window.personal_profile_page.status.setText(message)
                rebuild = False
        finally:
            try:
                if rebuild:
                    self.render(message, show_profile=not from_login)
                else:
                    self.idle_timer.start()
            finally:
                self._transitioning = False

    def _transition_from(self, window, action, *, renew=False, success=""):
        if window is self.window and not getattr(window, "_closing", False):
            self.transition(action, renew=renew, success=success)

    def _unlock_from(self, window, action, masks=()):
        if (window is not self.window or self._transitioning or self._shutting_down
                or window._closing or not getattr(window, "_profile_locked", False)):
            return
        self._transitioning = True
        self.idle_timer.stop()
        window.login_panel.prepare_unlock(masks)
        worker = self._unlock_worker = ProfileUnlockWorker(action, self)
        worker.authenticated.connect(self._show_unlock_progress)
        worker.finished.connect(self._unlock_finished)
        worker.start()

    @Slot()
    def _show_unlock_progress(self):
        if self._unlock_worker is None or self._close_after_unlock or self._shutting_down:
            return
        shutter = self.window.login_panel.shutter
        if shutter is not None and not self.window.motion_controller.reduced_motion:
            # Keep the whole login window opaque until the panel has closed.
            self._unlock_animation = shutter
            shutter.finished.connect(self._start_unlock_fade)
            shutter.start()
        else:
            self._start_unlock_fade()

    @Slot()
    def _start_unlock_fade(self):
        self._unlock_animation = None
        if self._unlock_worker is None or self._shutting_down:
            return
        if self._close_after_unlock:
            if self._unlock_waiting:
                self._finish_unlock()
            return
        if self.manager.encrypted and not self.window.motion_controller.reduced_motion:
            # Use the login window's motion policy while the unlock worker finishes.
            fade = self._unlock_animation = MotionVariantAnimation(self.window)
            fade.setStartValue(0.)
            fade.setEndValue(1.)
            fade.setDuration(720)
            fade.setEasingCurve(QEasingCurve.Type.InOutSine)
            fade.finished.connect(self._unlock_fade_finished)
        self._unlock_cover = ProfileLoadingWindow(self.window, reveal_only=True, login_fade=self._unlock_animation)
        self._unlock_cover.present(paint=self._unlock_waiting)
        if self._unlock_animation is not None:
            self._unlock_animation.start()
        else:
            self._unlock_fade_finished()

    @Slot()
    def _unlock_fade_finished(self):
        if self._unlock_worker is None or self._shutting_down:
            return
        self._unlock_animation = None
        if self._unlock_waiting:
            if self._close_after_unlock or self.window.motion_controller.reduced_motion:
                self._finish_unlock()
            else:
                # Leave the animation tick before the workspace reveal runs its event loop.
                QTimer.singleShot(0, self._unlock_finished)

    @Slot()
    def _unlock_finished(self):
        if self._unlock_worker is None:
            return
        if not self._close_after_unlock and self._unlock_animation is not None:
            self._unlock_waiting = True
            return
        if self._unlock_worker.error and self._unlock_cover is None and not self._close_after_unlock:
            # Rejected credentials never emit authenticated, so start the
            # panel animation here before replacing the locked window.
            self._unlock_waiting = True
            self._show_unlock_progress()
            return
        self._finish_unlock()

    def _finish_unlock(self):
        self._unlock_waiting = False
        worker, self._unlock_worker = self._unlock_worker, None
        worker.deleteLater()
        cover, self._unlock_cover = self._unlock_cover, None
        try:
            if self._close_after_unlock:
                try:
                    self.manager.lock()
                finally:
                    if cover is not None:
                        cover.close()
                        cover.deleteLater()
                    if self.tray is not None and not self._quit_requested:
                        self._close_after_unlock = False
                        self._unlock_animation = None
                        self.render()
                    else:
                        self.window.close()
                        if self.tray is None and not self.window.isVisible():
                            self.application.quit()
            else:
                if self.manager.active:
                    self._legacy_selected = False
                self.render(worker.error or "", loading=cover)
        finally:
            self._transitioning = False

    @Slot()
    def activate(self):
        if self._quit_requested or self._shutting_down or self._transitioning:
            return
        if self._detached:
            # A resume or second launch may beat the idle timer after sleep.
            self.check_idle()
        window = self.window
        if window is None or self._transitioning or self._shutting_down or getattr(window, "_closing", False):
            return
        self._detached = False
        if self.threads:
            self.threads.read_current()
        frame = self.threads.frame if self.threads else window
        if frame.isMinimized():
            frame.showNormal()
        frame.show()
        frame.raise_()
        frame.activateWindow()
        # A platform may retain the same focused native handle across hide/show
        # and omit the activation change. Restore widget shortcuts only when
        # the platform already gave this window focus.
        if (frame.windowHandle() is not None and self.application.focusWindow() is frame.windowHandle()
                and self.application.activeWindow() is None):
            self.application.setActiveWindow(frame)
        page = window.personal_profile_page
        login = getattr(window, "login_panel", None)
        if login is not None:
            login.show()
            login.raise_()
        if not self.manager.active and hasattr(page, "password"):
            page.password.setFocus()
        elif window._approval_panel is not None:
            window._approval_panel.setFocus()

    def render(self, message="", *, show_profile=False, loading=None):
        try:
            without_profile = (self.manager.locator is None and not self.manager.bootstrap_error
                               and not self.manager.deletion_pending and not self.manager.profile_deleted
                               and self._legacy_selected)
            if (loading is None and self.window is not None
                    and ((getattr(self.window, "_profile_locked", False) and self.manager.active)
                         or (without_profile and (getattr(self.window, "_profile_locked", False)
                                                  or getattr(self.window, "_profile_session", None) is not None)))):
                loading = ProfileLoadingCover(self.threads.frame if self.threads else self.window)
                loading.present()
            cover = loading or self.initial_cover
            self.initial_cover = None
            self._render(message, show_profile=show_profile, cover=cover)
        finally:
            try:
                if loading is not None:
                    try:
                        loading.dismiss(reveal=self.window)
                        if getattr(loading, "close_requested", False) and self.window is not None:
                            self.window.close()
                            if self.tray is None and not self.window.isVisible():
                                self.application.quit()
                    finally:
                        loading.deleteLater()
            finally:
                # Retired views must survive the fade's local event loop.
                self._collect_retired()

    def make_view(self, runtime_owner, host, error, preferences, *, old=None, legacy=False,
                  locked=False, setup_required=False, message="", section=None):
        options = {}
        if self.threads and self.window_factory is MainWindow:
            options["thread_stack"] = self.threads.stack
        window = self.window_factory(runtime_owner.service, host["hostname"], error,
                                     runtime_owner.inference, preferences, runtime=runtime_owner, **options)
        if self.tray is not None:
            window.notifications.shared_backend = self.tray
        window.shutdown_completed.connect(self._shutdown_completed)
        if old is not None:
            window.setGeometry(old.geometry())
        elif self.initial_geometry is not None:
            window.setGeometry(self.initial_geometry)
        window._owns_legacy = legacy
        if self.manager.active:
            window.bind_profile(self.manager.session)
        window._profile_manager = self.manager
        window.theme_controller.changed.connect(
            lambda window=window: self._remember_login_appearance(window))
        window.motion_controller.changed.connect(
            lambda window=window: self._remember_login_appearance(window))
        window.gui_language_changed.connect(
            lambda code, window=window: self._remember_login_language(window, code))
        if locked and self.manager.locator is not None:
            self.login_appearance.apply(window.theme_controller, self.manager.locator.profile_id)
            runtime = language_runtime()
            try:
                runtime.apply(runtime.prepare(self.login_language.code_for(self.manager.locator.profile_id)))
            except ValueError:
                runtime.apply(runtime.prepare("en"))
        location_error = self.manager.selection_error() if locked else None
        page = PersonalProfilePage(self.manager, window, message=message, login=locked,
                                   setup_required=setup_required, location_error=location_error)
        window.personal_profile_page = page
        page.transition_requested.connect(lambda action, window=window: self._transition_from(window, action))
        page.rotation_requested.connect(lambda action, window=window: self._transition_from(
            window, action, success=ui_text('Vault keys rotated. Sign in with your new password.')))
        page.unlock_requested.connect(lambda action, masks, window=window: self._unlock_from(window, action, masks))
        page.reload_requested.connect(lambda action, window=window: self._transition_from(window, action, renew=True))
        if locked:
            window.login_panel = ProfileLoginPanel(page, window)
        else:
            window.settings_panel.add_personal_page(page)
            if page.tabbed and section in page.sections:
                page.show_section(section)
        window.skill_settings_page.set_vault_guidance(self.manager.active and self.manager.encrypted,
            self.manager.guidance() if self.manager.active else False)
        if hasattr(page, "guidance"):
            page.guidance.toggled.connect(lambda enabled, window=window:
                window.skill_settings_page.set_vault_guidance(True, enabled) if window is self.window else None)
        return window

    def _render(self, message="", *, show_profile=False, cover=None):
        old = self.window
        old_frame = self.threads.frame if self.threads else old
        if self.threads:
            self.threads.stop()
            old_frame.hide()
            # Retired views may finish draining at different times. Do not
            # let deletion of the frame take a still-running page with it.
            for view in self.threads.views:
                if view is not old_frame:
                    view.setParent(None)
            self._retired.extend(view for view in self.threads.views if view is not old)
            self.threads.deleteLater()
            self.threads = None
        section = None
        if old is not None and self.manager.active:
            old_page = getattr(old, "personal_profile_page", None)
            old_session = getattr(old, "_profile_session", None)
            if (getattr(old_page, "tabbed", False) and old_session is not None
                    and old_session._vault.root == self.manager.locator.root):
                section = tuple(old_page.sections)[old_page.tabs.currentIndex()]
        if old is not None:
            if hasattr(cover, "ensure_painted"):
                cover.ensure_painted()
            old._closing = True
            old.setEnabled(False)
            old._greeting_save_timer.stop()
            old.notifications.shutdown()
            old.notification_sound.shutdown()
            old.settings_panel.hide()
            old.hide()
            self._retired.append(old)
        selected = (self.manager.locator is not None or self.manager.bootstrap_error
                    or self.manager.deletion_pending or self.manager.profile_deleted or self._legacy_pending is not None)
        setup_required = not selected and not self.manager.active and not self._legacy_selected
        if self.manager.active:
            session = self.manager.session
            try:
                service, host, error, inference = self.builder(profile_session=session)
                preferences = JsonStore(session.storage_path("state/ui_preferences_v1.json"))
            except Exception as build_error:
                message = public_error(build_error)
                self.manager.lock()
                service, host, error, inference, preferences = None, {"hostname": ""}, None, None, None
        elif selected or setup_required:
            service, host, error, inference, preferences = None, {"hostname": ""}, None, None, None
            # Locked errors are transient fixed messages, with no legacy file logger.
            root = logging.getLogger()
            for handler in tuple(root.handlers):
                root.removeHandler(handler)
                handler.close()
            root.addHandler(logging.NullHandler())
        else:
            if self.legacy_logging is not None:
                self.legacy_logging()
            service, host, error, inference = self.builder(session_credentials=True)
            preferences = JsonStore(self.manager.application_root / "state/ui_preferences_v1.json")
        locked = bool((selected or setup_required) and not self.manager.active)
        # The entry point must be able to shut down even a failed window build.
        self.runtime = WorkstationRuntime(service, inference)
        self.window = self.make_view(self.runtime, host, error, preferences, old=old_frame,
            legacy=not (selected or setup_required), locked=locked, setup_required=setup_required,
            message=message, section=section)
        if self.manager.active:
            self._remember_login_appearance(self.window)
            self._remember_login_language(self.window, self.window.gui_language_settings.code)
        page = self.window.personal_profile_page
        location_error = self.manager.selection_error() if locked else None
        if locked:
            self.window._profile_locked = True
            if setup_required:
                activity = ui_text('Profile setup required')
            elif self.manager.deletion_pending:
                activity = ui_text('Profile deletion needs a retry')
            elif self.manager.profile_deleted:
                activity = ui_text('Profile deleted')
            elif location_error is not None:
                activity = ui_text('Profile unavailable')
            else:
                activity = ui_text('Profile locked · Unlock to continue')
            self.window._intro_active = False
            self.window.startup_greeting.clear()
            self.window.startup_greeting.hide()
            self.window.input.setPlaceholderText("")
            self.window.activity.set_activity(activity)
            self.window._update_context_window()
            self.window.composer.setEnabled(False)
            for index, button in enumerate(self.window.settings_panel.navigation):
                button.setEnabled(False)
                self.window.settings_panel.pages.widget(index).setEnabled(False)
        # Restore must remain available when password/recovery unlock fails.
        if not self.manager.active and not self.manager.deletion_pending and not setup_required:
            page._buttons(((ui_text('Restore encrypted backup…'), lambda: restore_dialog(page, self.manager, page.transition_requested.emit)),))
        if not locked and callable(getattr(service, "open_thread", None)):
            from app.ui.threads import ThreadCoordinator
            self.threads = ThreadCoordinator(self, preferences)
        elif not locked:
            self.window.prepare_conversation_history()
        # Prepare history before disabling the parent of the history button.
        # Keep navigation out of the first frame and out of keyboard traversal.
        if locked or cover is not None:
            self.window.app_controls.hide()
            self.window.app_controls.setEnabled(False)
        if hasattr(cover, "prepare_reveal"):
            cover.prepare_reveal(self.window)
        elif old is not None:
            self.window.setWindowState(old_frame.windowState())
        if getattr(cover, "close_requested", False) is True:
            return
        if not self._detached:
            self.window.show()
        if locked:
            self.window.settings_panel.hide()
            self.window.login_panel.show()
            self.window.login_panel.raise_()
            self.window.login_panel.focus_password()
        elif show_profile:
            self.window.settings_panel.show_section("Personal profile")
            self.window.settings_panel.show()
            self.window.settings_panel.raise_()
            if hasattr(page, "password"):
                page.password.setFocus()
        self.last_activity = monotonic()
        self.idle_timer.start()

    def _remember_login_appearance(self, window):
        if window is self.window and self.manager.active and self.manager.locator is not None:
            motion = window.motion_controller
            self.login_appearance.remember(window.theme_controller.current, self.manager.locator.profile_id,
                font_id=window.theme_controller.font_identity,
                motion=motion.snapshot() if not (motion.settings.load_error or motion.settings.closed) else None)

    def _remember_login_language(self, window, code):
        if window is self.window and self.manager.active and self.manager.locator is not None:
            if not window.gui_language_settings.load_error:
                self.login_language.remember(code, self.manager.locator.profile_id)

    def _collect_retired(self):
        keep = []
        for window in self._retired:
            threads = (window.thread, window._history_list_thread,
                       window.attachment_tray.thread, window.skill_settings_page.thread)
            session = getattr(window, "_profile_session", None)
            pending = session is not None and session is self.manager.session and bool(session._resources)
            if pending or window is self._legacy_pending or any(thread is not None and thread.isRunning() for thread in threads):
                keep.append(window)
            else:
                window.deleteLater()
        self._retired = keep

    def eventFilter(self, watched, event):  # noqa: N802
        kind = event.type()
        closing_desktop = (kind == QEvent.Type.Close
                           and (watched is self.window or self.threads and watched is self.threads.frame)
                           and not watched._closing and not (self.threads and self.threads.closed))
        if closing_desktop and self.tray is not None and not self._quit_requested and not self._shutting_down:
            if getattr(self.window, "pending_update", None) or not self.tray.install():
                self._quit_requested = True
                self.idle_timer.stop()
            else:
                self._detached = True
                self.window.detach()
                if self._unlock_worker is None:
                    event.ignore()
                    return True
                # Cancel an unfinished unlock before returning to a hidden login.
                if self._unlock_cover is not None:
                    self._unlock_cover.hide()
        if self.threads and closing_desktop:
            self._quit_requested = True
            if self.tray is None:
                self._quit_on_close = self.application.quitOnLastWindowClosed()
                self.application.setQuitOnLastWindowClosed(False)
            self.threads.close_all(watched)
        if self._unlock_worker is not None and (
                watched is self.window and kind == QEvent.Type.Close
                or watched is self.application and kind == QEvent.Type.Quit):
            self._close_after_unlock = True
            self._unlock_worker.cancellation.cancel()
            event.ignore()
            return True
        if not self._detached and kind in {QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove,
                            QEvent.Type.Wheel, QEvent.Type.TouchBegin}:
            self.last_activity = monotonic()
            if self.threads and (kind == QEvent.Type.MouseButtonPress or kind == QEvent.Type.KeyPress
                                 and event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}):
                self.threads.left.note_input()
        return False

    def check_idle(self, *, now=None):
        self._collect_retired()
        if not self.manager.active or self._transitioning or self._shutting_down or (
                self.window is not None and self.window._closing):
            return
        try:
            minutes = self.manager.settings().load({}).get("idle_lock_minutes", 0)
            if type(minutes) is int and minutes > 0 and (monotonic() if now is None else now) - self.last_activity >= minutes * 60:
                self.transition(self.manager.lock)
        except Exception:
            self.transition(self.manager.lock)

    def shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        self.idle_timer.stop()
        if self.tray is not None:
            self.tray.shutdown()
            self.tray.deleteLater()
            self.tray = None
        if hasattr(self, "_quit_on_close"):
            self.application.setQuitOnLastWindowClosed(self._quit_on_close)
        if self._unlock_worker is not None:
            self._unlock_worker.cancellation.cancel()
            if not self._unlock_worker.wait(30000):
                self.shutdown_failed = True
                logging.getLogger(__name__).warning("Profile unlock did not stop before shutdown.")
                return
            self._unlock_worker.deleteLater()
            self._unlock_worker = None
            if self._unlock_cover is not None:
                self._unlock_cover.close()
                self._unlock_cover.deleteLater()
                self._unlock_cover = None
        window = self.window
        try:
            try:
                self._flush_preferences()
            finally:
                if self.threads:
                    self.threads.stop()
                    self.threads.release_siblings(window)
                if window is not None and window._close_worker is not None:
                    # Normal window close has already joined this worker. A
                    # programmatic Qt quit can bypass the close event.
                    window._close_worker.join(timeout=30)
                    if window._close_worker.is_alive():
                        raise TimeoutError("Desktop backend is still shutting down.")
                    self.shutdown_failed |= window._shutdown_failed
                else:
                    legacy = window is not None and self.manager.session is None
                    if legacy:
                        window._stop_profile_view()
                    try:
                        if self.runtime is not None:
                            self.runtime.revoke()
                            self.runtime.shutdown()
                    finally:
                        if legacy:
                            window._drain_profile_view()
        except Exception as error:
            self.shutdown_failed = True
            logging.getLogger(__name__).warning("Desktop shutdown failed (%s).", type(error).__name__)
        finally:
            try:
                self.manager.lock()
                credentials = getattr(self.runtime.inference, "credential_provider", None) if self.runtime else None
                if credentials is not None and getattr(credentials.session, "ephemeral", False):
                    credentials.session.lock()
            except Exception as error:
                self.shutdown_failed = True
                logging.getLogger(__name__).warning("Profile shutdown failed (%s).", type(error).__name__)
