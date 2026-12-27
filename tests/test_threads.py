"""Synthetic multi-thread Desktop integration. Never contacts a provider."""
from contextlib import contextmanager
import os
from pathlib import Path
from time import monotonic

import pytest

from tests.test_workstation import (QApplication, QTest, Qt, Stream, StreamingLocal, Tray, until)
from tests.test_agent_runtime import ScriptedModel
from tests.test_auto_compaction import setup as checkpoint_setup
from app.agent.bootstrap import build_agent_runtime
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore, TurnHistoryError
from app.inference.attachments import AttachmentError
from app.inference.protocol import ModelCapabilityCall, ModelResponse
from app.settings.agent import AgentFeatureConfig
from app.ui.profile_application import ProfileApplication
from app.ui.thread_panels import ThreadRow
from app.vault.temporary import TemporarySession, temporary_conversation
from app.vault.profiles import ProfileManager
from app.vault.types import VaultLocked


class Independent(Stream):
    def __init__(self, number):
        super().__init__()
        self.number = number
        self.inputs = []

    def respond(self, messages):
        self.inputs.append(str(messages))
        self.observer(f"Reviewing the project notes for draft {self.number}…")
        assert self.release.wait(60)
        return f"Draft {self.number} is ready."


def agent_for(root, number, shared):
    model = ScriptedModel([ModelResponse.calls((ModelCapabilityCall(provider_call_id="fixture-call",
        capability="filesystem.write_text", arguments={"path": str(root.parent / f"notes-{number}.txt"),
        "text": f"Draft {number}\n"}),)), ModelResponse.text(f"Saved draft {number}")])
    return build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True,
        filesystem_write_text_enabled=True), portable_root=root, state_directory=root / "state",
        workstation_agent=shared)


@contextmanager
def desktop(tmp_path, *, tools=False, encrypted=False, reopen=False, remember=None):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "installation"
    root.mkdir(exist_ok=True)
    manager = ProfileManager(root)
    open_profile = manager.select if reopen else manager.create
    open_profile(tmp_path / "first", encrypted=encrypted, password=b"synthetic test password 2027!")

    def builder(profile_session):
        services = []

        def compose(identity=None, *, temporary=False):
            number = len(services) + 1
            agent = agent_for(root, number, services[0].agent_runtime if services else None) if tools else None
            engine = None if agent else StreamingLocal(local=Independent(number), cloud=None)
            chat = TemporarySession() if temporary else None
            store = temporary_conversation(chat) if temporary else services[0].store.open_thread(
                identity) if services else ConversationStore(
                profile_session.storage_path("state/conversation_v1/conversation.json"))
            service = ConversationService(agent.model if agent else engine, store, agent_runtime=agent,
                                          automatic_titles=not temporary,
                                          memory=(services[0].memory if services else remember(store))
                                          if remember and not temporary else None,
                                          portable_root=root if agent else None)
            service.owns_memory = bool(remember) and not services
            service.profile_session = profile_session
            if temporary:
                service.temporary, service.profile_memory = chat, services[0].memory
                profile_session.register(clear=chat.lock)
            service.workstation_thread = True
            profile_session.register(stop=service.stop_for_profile, drain=service.drain_for_profile,
                                     clear=service.clear_for_profile)
            if not services:
                service.open_thread = compose
            services.append(service)
            return service, {"hostname": "Workstation"}, None, engine
        return compose()

    native = app.platformName() == "windows"
    owner = ProfileApplication(app, root, builder, manager=manager, persistent=native)
    if not native:
        owner.enable_tray(Tray())
    try:
        owner.start()
        assert owner.tray is not None
        owner.window.resize(1440, 900)
        QTest.qWait(120)
        yield owner
    finally:
        views = owner.threads.views if owner.threads else [owner.window]
        if owner.window:
            owner.request_quit()
            until(lambda: all(view._close_complete for view in views))
        owner.shutdown()
        app.removeEventFilter(owner)
        app.aboutToQuit.disconnect(owner.shutdown)
        for view in views:
            view.deleteLater()
        owner.deleteLater()
        app.processEvents()


def shot(owner, name):
    if target := os.getenv("ORSI_THREAD_SHOTS"):
        assert owner.application.platformName() == "windows"
        QTest.qWait(360)
        assert owner.window.grab().save(str(Path(target) / (name + ".png")))


def send(owner, prompt):
    view = owner.window
    view.notifications.enabled = False
    view.follow_up_toggle.setChecked(False)
    view.input.setPlainText(prompt)
    view.submit()
    until(lambda: view.runtime.partial_text or view.runtime.pending_approval or view.thread is None, 6)
    assert view.thread is not None, view.service.store.messages()
    return view


def test_thread_sidebar_groups_timer_and_finished_toggle(tmp_path):
    with desktop(tmp_path) as owner:
        nav = owner.threads.left
        project = str(tmp_path / "Field notes")
        rows = [ThreadRow("a", "One", "Running", False, project, True), ThreadRow("b", "Two", "Running", False, project, True)]
        groups = [("Active", rows), ("Finished", [("c", "Three", "Completed", False, None)])]
        nav.populate(groups, "a")
        assert nav.items.count() == 5
        assert nav.items.item(0).data(Qt.ItemDataRole.AccessibleDescriptionRole) == "Field notes"
        assert nav.items.item(4).data(Qt.ItemDataRole.AccessibleTextRole) == "Three, Finished"
        assert nav.timer.isActive() and set(nav.running) == {"a", "b"}
        started = nav.running["a"]
        nav.populate(groups, "b")
        toggle = nav.items.itemWidget(nav.finished_header)
        assert not toggle.isChecked() and toggle.text() == "Finished threads  (1)"
        assert nav.items.item(4).isHidden() and not nav.items.item(1).isHidden()
        plain = toggle.grab().toImage()
        QTest.mouseMove(toggle, toggle.rect().center())
        QApplication.processEvents()
        assert toggle.underMouse() and toggle.grab().toImage() == plain
        QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
        assert not nav.items.item(4).isHidden() and not toggle.hasFocus()
        QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
        assert not nav.finished_header.isHidden()
        nav.search.setText("Three")
        assert nav.items.item(0).isHidden() and nav.items.item(4).isHidden()
        nav.search.clear()
        nav.populate([("Active", rows[:1]), groups[1]], "c")
        assert nav.running == {"a": started} and nav.items.currentItem().isHidden()
        toggle = nav.items.itemWidget(nav.finished_header)
        assert not toggle.isChecked()
        QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
        assert not nav.items.currentItem().isHidden()
        nav.search.setText("One")
        assert nav.finished_header.isHidden()
        nav.search.clear()
        nav.populate(groups[1:], "c")
        assert not nav.timer.isActive() and not nav.running


def test_thread_navigation_keeps_native_window(tmp_path):
    from PySide6.QtCore import QEvent, QObject

    class FrameEvents(QObject):
        def __init__(self):
            super().__init__()
            self.changes = []

        def eventFilter(self, watched, event):
            if event.type() in (QEvent.Type.Hide, QEvent.Type.Show, QEvent.Type.WinIdChange,
                                QEvent.Type.WindowStateChange):
                self.changes.append(event.type())
            return False

    with desktop(tmp_path) as owner:
        host = owner.threads
        first = frame = owner.window
        first.input.setPlainText("Keep this draft")
        first_id = first.service.store.session_id
        handle, geometry = int(frame.winId()), frame.geometry()
        events = FrameEvents()
        frame.installEventFilter(events)

        def stable():
            QTest.qWait(60)
            assert not events.changes
            assert frame.isVisible() and frame is owner.window.window()
            assert frame.geometry() == geometry and int(frame.winId()) == handle
            assert owner.window.input.isVisible()
            assert [v for v in host.views if v._root.isVisible()] == [owner.window]

        QTest.mouseClick(owner.window.new_session_button, Qt.MouseButton.LeftButton)
        second = owner.window
        assert second is not first
        stable()
        second_id = second.service.store.session_id
        second.input.setPlainText("Second draft")
        host.select(first_id)
        stable()
        assert first.input.toPlainText() == "Keep this draft"
        host.select(second_id)
        stable()
        assert second.input.toPlainText() == "Second draft"
        frame.removeEventFilter(events)
        second.window_controls.maximize.click()
        until(frame.isMaximized, 4)
        host.select(first_id)
        assert frame.isMaximized() and owner.window is first
        host.select(second_id)
        assert frame.isMaximized() and owner.window is second
        second.window_controls.maximize.click()
        until(lambda: not frame.isMaximized(), 4)
        frame.close()
        assert owner._detached and not frame.isVisible() and not second._closing
        owner.activate()
        until(second.input.isVisible, 4)
        assert int(frame.winId()) == handle and owner.window is second
        assert second.input.toPlainText() == "Second draft"


def test_finished_toggle_keeps_list_width_when_scrollbar_is_needed(tmp_path):
    with desktop(tmp_path) as owner:
        nav = owner.threads.left
        bar = nav.items.verticalScrollBar()
        nav.populate([("Finished", [(str(i), f"Thread {i}", "Completed", False, None) for i in range(40)])], None)
        QApplication.processEvents()
        width = nav.items.viewport().width()
        assert not bar.maximum() and not bar.isEnabled()
        toggle = nav.items.itemWidget(nav.finished_header)
        toggle.click()
        QApplication.processEvents()
        assert bar.maximum() and bar.isEnabled() and nav.items.viewport().width() == width
        toggle.click()
        QApplication.processEvents()
        assert not bar.maximum() and not bar.isEnabled() and nav.items.viewport().width() == width


def show_finished(host):
    host.left._toggle_finished(True)


def thread_groups(host):
    items = host.left.items
    groups = {}
    for index in range(items.count()):
        item = items.item(index)
        if item.isHidden():
            continue
        key = item.data(Qt.ItemDataRole.UserRole)
        if not key:
            section = item.data(Qt.ItemDataRole.AccessibleTextRole)
            groups.setdefault(section, [])
        else:
            groups[section].append(key)
    return groups


def test_new_thread_reuses_blank_composer_and_ignores_empty_archives(tmp_path):
    with desktop(tmp_path) as owner:
        host = owner.threads
        show_finished(host)
        first = owner.window
        store = first.service.store
        empty = store.open_thread()
        host.reload_catalog()
        host.refresh()
        assert empty.session_id in host.records
        for _ in range(10):
            owner.window.new_session_button.click()
        assert host.views == [first] and not thread_groups(host)
        assert [row["session_id"] for row in store.thread_catalog()] == [empty.session_id]

        first.input.setPlainText("Keep my unsent draft")
        assert thread_groups(host) == {"Active": [store.session_id]}
        for _ in range(10):
            owner.window.new_session_button.click()
        blank = owner.window
        assert blank is not first and len(host.views) == 2
        assert len(store.thread_catalog()) == 2 and host.left.items.currentItem() is None
        host.select(store.session_id)
        assert owner.window is first and first.input.toPlainText() == "Keep my unsent draft"
        host.new_thread()
        assert owner.window is blank and len(host.views) == 2
        workspace = tmp_path / "Other workspace"
        workspace.mkdir()
        blank._select_directory(workspace)
        host.select(store.session_id)
        host.new_thread()
        assert owner.window is not blank and owner.window.service.selected_directory is None
        host.select(store.session_id)
        first.input.clear()
        assert not thread_groups(host)


def test_attachment_only_draft_is_preserved_when_opening_new_thread(tmp_path):
    with desktop(tmp_path) as owner:
        host = owner.threads
        first = owner.window
        source = tmp_path / "draft.txt"
        source.write_text("Synthetic notes")
        show_finished(host)
        first.attachment_tray.add_paths([source])
        until(lambda: not first.attachment_tray.is_processing)
        assert first.attachment_tray.count == 1
        host.new_thread()
        assert owner.window is not first and not owner.window.attachment_tray.count
        assert thread_groups(host) == {"Active": [first.service.store.session_id]}
        host.select(first.service.store.session_id)
        assert owner.window is first and first.attachment_tray.count == 1


def test_finished_toggle_includes_all_inactive_outcomes(tmp_path):
    with desktop(tmp_path) as owner:
        host = owner.threads
        owner.window.input.setPlainText("Unsent draft")
        draft = owner.window.service.store.session_id
        outcomes = ["failed", "cancelled", "interrupted", "incomplete", "completed"]
        for index, outcome in enumerate(outcomes):
            host.records[outcome] = dict(host.records[draft], session_id=outcome, status=outcome,
                                         title=outcome, named=True, activity_at=f"2000-01-0{index + 1}")
        host.refresh()
        assert thread_groups(host) == {"Active": [draft], "Finished": []}
        nav = host.left
        toggle = nav.items.itemWidget(nav.finished_header)
        assert toggle.text() == "Finished threads  (5)"
        toggle.click()
        assert thread_groups(host) == {"Active": [draft], "Finished": [*reversed(outcomes)]}
        toggle.click()
        assert all(item_for(nav, outcome).isHidden() for outcome in outcomes)
        nav.search.setText("failed")
        assert toggle.text() == "Finished threads  (1)"
        toggle.click()
        assert thread_groups(host) == {"Finished": ["failed"]}
        assert nav.items.item(nav.items.count() - 1).data(Qt.ItemDataRole.AccessibleTextRole) == "failed, Failed"


def test_switch_concurrent_streams_detach_and_cancel(tmp_path):
    with desktop(tmp_path) as owner:
        host = owner.threads
        show_finished(host)
        project = tmp_path / "Field notes"
        project.mkdir()
        owner.window._select_directory(project)
        first = send(owner, "Review the release notes")
        key = first.service.store.session_id
        owner.window.new_session_button.click()
        assert owner.window is not first
        second = send(owner, "Check the installation guide")
        other = second.service.store.session_id
        assert first.runtime.partial_text != second.runtime.partial_text
        assert "release notes" not in second.inference.local.inputs[0]
        assert host.active == 2 and other != key and first.worker.run_id != second.worker.run_id
        assert host.right.fields["Active"].text() == "2"
        shot(owner, "concurrent")
        second.history_button.click()
        assert not host.left.isVisible() and host.right.isVisible()
        shot(owner, "inspector")
        second.inspect_button.click()
        assert not host.right.isVisible()
        shot(owner, "chat")
        second.history_button.click()
        assert host.left.isVisible()
        shot(owner, "threads")
        second.inspect_button.click()
        second.new_session_button.click()
        third = send(owner, "Explain `merge` conflicts")
        latest = third.service.store.session_id
        assert host.active == 3 and host.right.fields["Active"].text() == "3"
        assert len({view.worker.run_id for view in (first, second, third)}) == 3
        until(lambda: host.records[latest]["named"])
        assert host.records[latest]["title"] == "Explain merge conflicts"
        assert thread_groups(host) == {"Active": [latest, other, key]}
        host.new_thread()
        fourth = owner.window
        draft = fourth.service.store.session_id
        fourth.input.setPlainText("Keep this draft")
        assert thread_groups(host) == {"Active": [draft, latest, other, key]}
        shot(owner, "grouped")
        sampler = host.sampler
        before = monotonic()
        items = host.left.items
        first_item = next(items.item(index) for index in range(items.count())
                          if items.item(index).data(Qt.ItemDataRole.UserRole) == key)
        host.left.moved.clear()  # The draft set by the test moved rows without a real key press.
        QTest.mouseClick(items.viewport(), Qt.MouseButton.LeftButton, pos=items.visualItemRect(first_item).center())
        assert monotonic() - before < 2 and owner.window is first and host.sampler is sampler
        assert first.chat.stream_preview.text() == first.runtime.partial_text
        workers = first.worker, second.worker
        first.close()
        assert not first.isVisible() and all(v.thread.isRunning() for v in (first, second, third))
        owner.activate()
        assert owner.window is first and workers == (first.worker, second.worker)
        first.cancel_current_task()
        until(lambda: first.thread is None)
        assert first.inference.local.stopped.is_set() and not second.inference.local.stopped.is_set()
        assert thread_groups(host) == {"Active": [key, draft, latest, other]}
        third.inference.local.release.set()
        until(lambda: third.thread is None)
        second.inference.local.release.set()
        until(lambda: second.thread is None)
        assert thread_groups(host) == {"Active": [other, latest, key, draft]}
        assert host.unread == {other, latest} and host.active == 0 and not host.left.timer.isActive()
        assert host.right.fields["Active"].text() == "0"
        assert {key: listed(host, key).status for key in (other, latest)} == dict.fromkeys((other, latest), "Completed")
        assert listed(host, other).elapsed == host.elapsed[other] == host.state.load()["elapsed"][other]
        shot(owner, "unread")
        host.select(other)
        assert owner.window is second and other not in host.unread
        assert "Draft 2" in second.service.store.messages()[-1]["content"]
        assert "Draft 2" not in str(first.service.store.messages())
        host.select(draft)
        assert fourth.input.toPlainText() == "Keep this draft"
        assert thread_groups(host) == {"Active": [other, latest, key, draft]}
        assert other not in host.elapsed


def item_for(nav, identity):
    return next(nav.items.item(index) for index in range(nav.items.count())
                if nav.items.item(index).data(Qt.ItemDataRole.UserRole) == identity)


def listed(host, identity):
    return item_for(host.left, identity).data(Qt.ItemDataRole.UserRole + 2)[0]


def right_click(nav, identity):
    from PySide6.QtGui import QContextMenuEvent
    view = nav.items.viewport()
    point = nav.items.visualItemRect(item_for(nav, identity)).center()
    QTest.mouseClick(view, Qt.MouseButton.RightButton, pos=point)
    QApplication.sendEvent(view, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, view.mapToGlobal(point)))


def test_threads_stay_active_until_the_user_finishes_them(tmp_path):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QMenu
    from app.ui.thread_panels import finish_area

    def button_at(nav, key):
        return finish_area(nav.items.visualItemRect(item_for(nav, key))).center()

    def finish_action(host, key):
        host.left.moved.clear()
        right_click(host.left, key)
        menu = next(menu for menu in host.left.findChildren(QMenu) if menu.isVisible())
        menu.close()
        return next(action for action in menu.actions() if action.text() in {"Finish", "Move to active"})

    with desktop(tmp_path) as owner:
        host, nav = owner.threads, owner.threads.left
        view = nav.items.viewport()
        keys = []
        for prompt in ("Review the release notes", "Check the installation guide", "Compare the two drafts"):
            window = send(owner, prompt)
            key = window.service.store.session_id
            assert not listed(host, key).can_finish and not finish_action(host, key).isEnabled()
            window.inference.local.release.set()
            until(lambda: window.thread is None and listed(host, key).status == "Completed")
            keys.append(key)
            host.new_thread()
        first, second, third = keys
        blank = owner.window
        for key in keys:  # Opening threads changes nothing.
            host.select(key)
        host.select(blank.service.store.session_id)
        assert thread_groups(host) == {"Active": [third, second, first]}
        assert all(listed(host, key).can_finish for key in keys)

        # A press that leaves the button does nothing, and the button never opens the thread.
        nav.moved.clear()
        QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=button_at(nav, third))
        QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=button_at(nav, third) - QPoint(80, 0))
        assert thread_groups(host) == {"Active": [third, second, first]} and owner.window is blank
        # A second quick click lands on the row that moved up and is ignored.
        point = button_at(nav, third)
        QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point)
        assert button_at(nav, second) == point
        QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point)
        show_finished(host)
        assert thread_groups(host) == {"Active": [second, first], "Finished": [third]}
        assert owner.window is blank and listed(host, third).status == "Finished"
        assert not listed(host, third).can_finish

        # The menu does the same and can undo it. A pinned thread keeps its place.
        action = finish_action(host, third)
        assert action.text() == "Move to active"
        action.trigger()
        assert thread_groups(host) == {"Active": [third, second, first]}
        host.toggle_pin(second)
        assert not listed(host, second).can_finish
        finish_action(host, second).trigger()
        assert thread_groups(host)["Pinned"] == [second] and listed(host, second).status == "Finished"
        host.toggle_pin(second)
        finish_action(host, first).trigger()
        assert thread_groups(host) == {"Active": [third], "Finished": [second, first]}
        # New work makes a finished thread active again.
        host.select(first)
        assert thread_groups(host) == {"Active": [third], "Finished": [second, first]}
        window = owner.window
        window.inference.local.release.clear()
        send(owner, "Continue the review")
        assert thread_groups(host) == {"Active": [first, third], "Finished": [second]}
        window.inference.local.release.set()
        until(lambda: window.thread is None and listed(host, first).status == "Completed")
    with desktop(tmp_path, reopen=True) as owner:
        host = owner.threads
        show_finished(host)
        assert thread_groups(host) == {"Active": [first, third], "Finished": [second]}


def test_provider_logo_stays_in_the_corner_of_unfinished_threads(tmp_path):
    from PySide6.QtCore import QRect
    from app.ui.thread_panels import finish_area, provider_area

    rect = QRect(0, 0, 210, 46)
    row = ThreadRow("a", "A long title that would run under the logo", "Running", False, None, True, provider="subscription")
    done = row._replace(active=False, status="Completed", unfinished=True)
    assert row.shows_provider and done.shows_provider and done.can_finish and not row.can_finish
    assert not done._replace(unfinished=False).shows_provider and not row._replace(provider=None).shows_provider
    assert rect.contains(provider_area(rect)) and rect.contains(finish_area(rect))
    assert not provider_area(rect).intersects(finish_area(rect))
    with desktop(tmp_path) as owner:
        host, nav = owner.threads, owner.threads.left

        def pixels(shown):
            nav.populate([("Active", [shown])], None)
            image = nav.items.viewport().grab(provider_area(nav.items.visualItemRect(item_for(nav, "a")))).toImage()
            return {image.pixel(x, y) for x in range(image.width()) for y in range(image.height())}
        def title(shown):
            nav.populate([("Active", [shown])], None)
            place = nav.items.visualItemRect(item_for(nav, "a"))
            return nav.items.viewport().grab(place.adjusted(0, 0, -28, -22)).toImage()
        for shown in (row, done):  # The title keeps its full width.
            assert title(shown) == title(shown._replace(provider=None))
        for shown in (row, done):  # The logo is drawn there, and no title reaches it.
            blank = shown._replace(title="A")
            assert len(pixels(blank)) > 5 and pixels(shown) == pixels(blank)
            assert len(pixels(blank._replace(provider=None))) == 1
        # The same place while it runs, when it is done, and pinned.
        assert pixels(row._replace(title="A")) == pixels(done) == pixels(done._replace(pinned=True))
        window = send(owner, "Review the release notes")
        key = window.service.store.session_id
        assert listed(host, key).provider == "local" and listed(host, key).shows_provider
        window.inference.local.release.set()
        until(lambda: window.thread is None and listed(host, key).status == "Completed")
        assert listed(host, key).can_finish and listed(host, key).shows_provider
        host.new_thread()
        latest = send(owner, "Check the installation guide")
        latest.inference.local.release.set()
        until(lambda: latest.thread is None)
        keys = {key, latest.service.store.session_id}
    with desktop(tmp_path, reopen=True) as owner:  # Known without opening the thread.
        host = owner.threads
        key, = keys - host._live().keys()
        assert listed(host, key).provider == "local" and listed(host, key).shows_provider
        host.set_finished(key, True)
        show_finished(host)
        assert not listed(host, key).shows_provider


def test_inspector_keeps_the_plan_in_view_only_while_it_is_used(tmp_path, monkeypatch):
    from time import time
    from types import SimpleNamespace
    from app.subscription.codex_account import Usage, UsageWindow

    with desktop(tmp_path) as owner:
        host, panel = owner.threads, owner.threads.right
        height = panel.maximumHeight()
        host.show_plan()
        assert panel.plan.isHidden()
        asked = []
        account = SimpleNamespace(signed_in=True, usage=Usage(
            (UsageWindow(300, 42, time() + 3600), UsageWindow(10_080, 91, time() + 5 * 86_400)), False))
        view = owner.window
        view.subscription_links = {"subscription": SimpleNamespace(account=account, refresh=lambda: asked.append(1), close=lambda: None)}
        real = view.inference
        view.inference = SimpleNamespace(mode="subscription")
        try:
            host.sample()
            assert not panel.plan.isHidden() and [row.bar.used for row in panel.plan_rows] == [42, 91]
            assert str(panel.plan_rows[0].detail.text()).startswith("42% · resets ")
            assert "42% used" in panel.plan_rows[0].toolTip() and panel.maximumHeight() > height
            assert len(asked) == 1
            host.sample()
            assert len(asked) == 1  # Not with every reading of the computer.
            account.usage = Usage((UsageWindow(300, 100, time() - 5),), True)
            host.plan_asked["subscription"] -= 60
            host.sample()
            assert len(asked) == 2 and panel.plan_rows[1].isHidden()  # A passed reset is asked for sooner.
            host.toggle(1, False)
            host.plan_asked = {}
            host.sample()
            assert len(asked) == 2  # Nothing is asked for a hidden inspector.
            host.toggle(1, True)
            assert len(asked) == 3
            account.signed_in = False
            host.show_plan()
            assert panel.plan.isHidden() and panel.maximumHeight() == height
            account.signed_in, view.inference.mode = True, "cloud"
            host.show_plan()
            assert panel.plan.isHidden()
        finally:
            view.inference, view.subscription_links = real, {}


@pytest.mark.parametrize("temporary, mode", ((False, "subscription"), (True, "subscription"), (False, "claude"), (True, "claude")))
def test_a_new_thread_keeps_the_mode_of_the_one_in_view(tmp_path, monkeypatch, temporary, mode):
    from app.subscription.claude_engine import ClaudeInferenceEngine
    from app.subscription.codex_engine import CodexInferenceEngine
    from tests.test_subscription_engine import FakeServer
    from tests.test_subscription_ui import WindowAccount

    account = WindowAccount(FakeServer())
    engine = StreamingLocal
    monkeypatch.setitem(globals(), "StreamingLocal", lambda **engines: engine(
        **engines, **{mode: (ClaudeInferenceEngine if mode == "claude" else CodexInferenceEngine)(account)}))  # It starts in Local mode, like a configured default.
    with desktop(tmp_path) as owner:
        host, first = owner.threads, owner.window
        assert first.inference.mode == "local"
        first.model_selector.setCurrentIndex(first.model_selector.findData(mode))
        assert first.inference.mode == mode
        first.input.setPlainText("Synthetic draft")
        host.select(None, temporary=temporary)
        opened = owner.window
        assert opened is not first and opened.inference.mode == mode
        assert opened.model_selector.currentData() == mode
        assert str(opened.composer_model_selector.currentData()).startswith(mode + ":")
        assert first.inference.mode == mode and first.input.toPlainText() == "Synthetic draft"

        # Never another recipient in silence: without the mode, no thread opens.
        monkeypatch.setattr(engine, "restore_thread_mode", lambda *_: (_ for _ in ()).throw(RuntimeError()))
        opened.input.setPlainText("Another draft")
        count = len(host.views)
        host.select(None, temporary=temporary)
        assert owner.window is opened and len(host.views) == count
        opened.input.clear()
        first.input.clear()


def test_saved_history_without_an_open_list_stays_finished(tmp_path):
    with desktop(tmp_path) as owner:
        host = owner.threads
        keys = []
        for prompt in ("Review the release notes", "Check the installation guide"):
            window = send(owner, prompt)
            window.inference.local.release.set()
            until(lambda: window.thread is None)
            keys.append(window.service.store.session_id)
            host.new_thread()
        state = host.state
        host.unread = {keys[1]}
        host.save()
    saved = state.load()
    del saved["open"]
    state.save(saved)
    with desktop(tmp_path, reopen=True) as owner:
        show_finished(owner.threads)
        assert thread_groups(owner.threads) == {"Active": [keys[1]], "Finished": [keys[0]]}


def test_unopened_thread_keeps_its_run_time_after_restart(tmp_path):
    with desktop(tmp_path) as owner:
        host = owner.threads
        owner.window.input.setPlainText("Keep this draft")
        host.new_thread()
        view = send(owner, "Review the release notes")
        key = view.service.store.session_id
        host.new_thread()
        host.left.running[key] -= 75
        view.inference.local.release.set()
        until(lambda: view.thread is None and key in host.unread)
        assert thread_groups(host) == {"Active": [key, owner.threads.views[0].service.store.session_id]}
        assert listed(host, key).elapsed >= 75
        elapsed = host.elapsed[key]
        QTest.qWait(1100)
        host.refresh()
        assert listed(host, key).elapsed == elapsed
        dot = host.left.items.visualItemRect(item_for(host.left, key))
        image = host.left.items.viewport().grab().toImage()
        colors = [image.pixelColor(x, y) for x in range(8, 18) for y in range(dot.center().y() - 6, dot.center().y() + 6)]
        assert any(c.red() > 150 and c.green() > 120 and c.blue() < 110 for c in colors)
        assert not any(c.green() > c.red() + 40 for c in colors)
    with desktop(tmp_path, reopen=True) as owner:
        host = owner.threads
        assert owner.window.service.store.session_id != key
        assert thread_groups(host) == {"Active": [key]}
        assert listed(host, key).unread and listed(host, key).elapsed == elapsed
        host.select(key)
        assert thread_groups(host) == {"Active": [key]} and key not in host.elapsed
        assert not listed(host, key).unread
        assert not host.state.load()["elapsed"]


def test_unanswered_question_replaces_finished_status(tmp_path, monkeypatch):
    from tests.test_greeting_questions import TASK_FORM, TASK_REPLY, structured

    monkeypatch.setattr(Independent, "respond", lambda self, messages: structured(TASK_REPLY, TASK_FORM)
                        if "Answered" not in str(messages) else "The document is ready.")

    def ask(owner, text):
        view = owner.window
        view.notifications.enabled = False
        view.follow_up_toggle.setChecked(False)
        view.input.setPlainText(text)
        view.submit()
        return view

    with desktop(tmp_path) as owner:
        host = owner.threads
        owner.window.input.setPlainText("Keep this draft")
        host.new_thread()
        view = ask(owner, "Create a document about the garden")
        key = view.service.store.session_id
        host.new_thread()
        until(lambda: view.thread is None and key in host.unread)
        row = listed(host, key)
        assert (row.status, row.unread, row.active) == ("Question", True, False)
        assert item_for(host.left, key).data(Qt.ItemDataRole.AccessibleTextRole).endswith(", Question")
    with desktop(tmp_path, reopen=True) as owner:
        host = owner.threads
        assert owner.window.service.store.session_id != key and listed(host, key).status == "Question"
        host.select(key)
        view = owner.window
        assert view._latest_questions()[1] is not None and key not in host.unread
        assert thread_groups(host)["Active"] == [key]
        row = listed(host, key)
        assert row.status == "Question" and row.elapsed == host.state.load()["elapsed"][key]
        view._answer_in_chat()
        ask(owner, "Answered: a short one")
        until(lambda: view.thread is None and listed(host, key).status == "Completed")
        assert thread_groups(host)["Active"] == [key] and not host.state.load()["elapsed"]
        # A question asked in the open thread also stays listed, until the user finishes it.
        host.new_thread()
        view = ask(owner, "Create a document about the pond")
        until(lambda: view.thread is None and view._latest_questions()[1] is not None)
        latest = view.service.store.session_id
        assert latest not in host.unread and thread_groups(host)["Active"] == [latest, key]
        host.set_finished(latest, True)
        assert thread_groups(host)["Active"] == [key]
        assert listed(host, latest).status == "Question" and listed(host, latest).elapsed is None


def test_question_mark_replaces_dot_in_the_same_color(tmp_path):
    with desktop(tmp_path) as owner:
        nav = owner.threads.left

        def marker(status):
            nav.clear()
            nav.populate([("Active", [ThreadRow("a", "One", status, False, None, elapsed=5)])], None)
            rect = nav.items.visualItemRect(item_for(nav, "a"))
            image = nav.items.viewport().grab().toImage()
            colors = {(x, y): image.pixelColor(x, y) for x in range(3, 21) for y in range(rect.top(), rect.bottom())}
            return {point for point, c in colors.items() if c.red() > 150 and c.green() > 120 and c.blue() < 110}

        dot, question = marker("Completed"), marker("Question")
        assert dot and question and dot != question
        assert max(y for _, y in question) - min(y for _, y in question) > max(y for _, y in dot) - min(y for _, y in dot)


def test_presses_on_rows_that_just_moved_are_ignored(tmp_path):
    with desktop(tmp_path) as owner:
        nav = owner.threads.left
        nav.picked.disconnect()
        nav.menu_requested.disconnect()
        picked, menus = [], []
        nav.picked.connect(picked.append)
        nav.menu_requested.connect(lambda identity, _: menus.append(identity))
        rows = [ThreadRow(key, key, "Running", False, None, True) for key in "abc"]
        nav.clear()
        nav.populate([("Active", rows)], None)

        def click(key):
            QTest.mouseClick(nav.items.viewport(), Qt.MouseButton.LeftButton,
                             pos=nav.items.visualItemRect(item_for(nav, key)).center())

        click("b")
        assert picked == ["b"]
        nav.last_input = float("-inf")
        nav.populate([("Active", [rows[0], rows[2], rows[1]])], None)
        click("c")
        right_click(nav, "b")
        assert picked == ["b"] and not menus
        click("a")
        assert picked == ["b", "a"]
        nav.moved = {key: at - 1 for key, at in nav.moved.items()}
        click("c")
        right_click(nav, "b")
        assert picked == ["b", "a", "c"] and menus == ["b"]
        assert nav.items.currentItem() is item_for(nav, "c")
        # The user's own click explains the movement that follows it.
        nav.populate([("Active", rows)], None)
        click("b")
        assert picked == ["b", "a", "c", "b"]


def test_memory_choices_in_settings_and_the_thread_menu(tmp_path):
    from PySide6.QtWidgets import QMenu
    from app.memory.recall import ConversationMemory
    from app.settings.memory import MemorySettings
    from app.state.storage import JsonStore

    def item(host, key):
        host.left.moved.clear()
        right_click(host.left, key)
        menu = next(menu for menu in host.left.findChildren(QMenu) if menu.isVisible())
        menu.close()
        return next((action for action in menu.actions() if action.text() in {"Keep out of memory", "Use in memory"}), None)

    path = tmp_path / "memory_v1.json"
    with desktop(tmp_path, remember=lambda store: ConversationMemory(store, MemorySettings(JsonStore(path)))) as owner:
        host, memory = owner.threads, owner.threads.root.memory
        first = owner.window
        first.input.setPlainText("A private draft")
        host.refresh()
        key = first.service.store.session_id
        # A new chat can be kept out before its first message is sent.
        item(host, key).trigger()
        assert memory.settings.excluded == {key}
        assert item(host, key).text() == "Use in memory"
        item(host, key).trigger()
        assert not memory.settings.excluded
        host.new_thread()
        second = owner.window
        assert second is not first and second.service.memory is memory
        assert second.memory_toggle.isChecked() and not second.memory_folders_toggle.isChecked()
        second.memory_folders_toggle.click()
        assert first.memory_folders_toggle.isChecked()
        second.memory_toggle.click()
        for view in (first, second):
            assert not view.memory_toggle.isChecked() and not view.memory_folders_toggle.isEnabled()
        assert JsonStore(path).load()["enabled"] is False
        assert item(host, key) is None
        shot(owner, "memory-settings")


def test_pin_and_rename_from_thread_menu(tmp_path):
    from PySide6.QtWidgets import QInputDialog, QLineEdit, QMenu

    def choose(host, key, text):
        host.left.moved.clear()  # Runs started by the test move rows without a real key press.
        right_click(host.left, key)
        menu = next(menu for menu in host.left.findChildren(QMenu) if menu.isVisible())
        action = next(action for action in menu.actions() if action.text() == text)
        assert action.isEnabled()
        menu.close()
        action.trigger()

    with desktop(tmp_path) as owner:
        host = owner.threads
        first = send(owner, "Review the release notes")
        key = first.service.store.session_id
        first.inference.local.release.set()
        until(lambda: first.thread is None and host.records[key]["named"])
        host.new_thread()
        second = send(owner, "Check the installation guide")
        other = second.service.store.session_id
        until(lambda: host.records[other]["named"])
        show_finished(host)
        host.set_finished(key, True)
        assert thread_groups(host) == {"Active": [other], "Finished": [key]}
        choose(host, key, "Pin")
        assert thread_groups(host) == {"Pinned": [key], "Active": [other]} and listed(host, key).pinned
        assert item_for(host.left, key).data(Qt.ItemDataRole.AccessibleTextRole).endswith("Finished, Pinned")
        choose(host, other, "Pin")
        assert thread_groups(host) == {"Pinned": [key, other]} and host.active == 1
        choose(host, other, "Unpin")

        # A running thread shows the new name now and saves it when the run ends.
        choose(host, other, "Rename")
        dialog = owner.window.findChild(QInputDialog)
        assert dialog.findChild(QLineEdit).maxLength() == 24
        dialog.setTextValue("  My   install notes ")
        dialog.accept()
        assert listed(host, other).title == "My install notes"
        assert host.state.load()["names"] == {other: "My install notes"}
        second.inference.local.release.set()
        until(lambda: second.thread is None and not host.names)
        assert second.service.store.thread_summary()["title"] == "My install notes"
        host.rename(key, "Release review")
        host.rename(key, "   ")
        assert first.service.store.thread_summary()["title"] == "Release review" and not host.names
    with desktop(tmp_path, reopen=True) as owner:
        host = owner.threads
        show_finished(host)
        assert thread_groups(host)["Pinned"] == [key] and listed(host, key).title == "Release review"
        assert listed(host, other).title == "My install notes"
        closed = other if owner.window.service.store.session_id != other else key
        host.rename(closed, "Closed thread")
        assert listed(host, closed).title == "Closed thread" and not host.names
        host.select(closed)
        assert owner.window.service.store.thread_summary()["title"] == "Closed thread"


def test_closed_thread_with_unrecovered_evidence_keeps_its_name(tmp_path):
    with desktop(tmp_path, encrypted=True) as owner:
        host = owner.threads
        root = owner.window.service.store
        thread = root.open_thread()
        thread.append("user", "Question")
        path = root._archive_path(thread.session_id)
        assert root.rename_session(thread.session_id, "First name") is True
        (path / "pending_evidence_v1").write_bytes(b"{}")
        before = root._archive_signature(path)
        assert root.rename_session(thread.session_id, "New name") is False
        assert root._archive_signature(path) == before


@pytest.mark.parametrize("switch", [True, False])
def test_revoke_entire_unlock(tmp_path, switch):
    with desktop(tmp_path, encrypted=True) as owner:
        session, host = owner.manager.session, owner.threads
        first = send(owner, "First protected question")
        host.new_thread()
        second = send(owner, "Second protected question")
        engines = [view.inference.local for view in (first, second)]
        second.close()
        owner.transition((lambda: owner.manager.create(tmp_path / "other", encrypted=False))
                         if switch else owner.manager.lock)
        assert host.closed and not host.records and not host.unread
        assert all(engine.stopped.is_set() and engine.closes == 1 for engine in engines)
        assert all(view.runtime.revoked and not view.runtime.partial_text for view in (first, second))
        with pytest.raises(VaultLocked):
            session.require_active()
        owner.activate()
        assert owner.manager.active is switch
        if switch:
            assert len(owner.threads.records) == 1 and not owner.runtime.service.store.messages()


def test_competing_approvals(tmp_path):
    with desktop(tmp_path, tools=True) as owner:
        host = owner.threads
        root = owner.manager.application_root.parent
        owner.window.service.store.rename_session(owner.window.service.store.session_id, "Release notes")
        a, b = root / "notes-1.txt", root / "notes-2.txt"
        first = send(owner, f'Write text to "{a}":\nDraft 1')
        host.new_thread()
        owner.window.service.store.rename_session(owner.window.service.store.session_id, "Installation guide")
        second = send(owner, f'Write text to "{b}":\nDraft 2')
        one, two = first.service.agent_runtime, second.service.agent_runtime
        assert one.executor is two.executor and one.approval_manager is not two.approval_manager
        x, y = first.runtime.pending_approval.approval_id, second.runtime.pending_approval.approval_id
        assert thread_groups(host) == {"Active": [second.service.store.session_id, first.service.store.session_id]}
        assert x != y and not a.exists() and not b.exists()
        with pytest.raises((LookupError, ValueError)):
            one.resolve_approval(y, True)
        assert two.approval_status(y) == "pending"
        shot(owner, "approval")
        second.close()
        owner.activate()
        assert second._approval_panel._record.approval_id == y
        until(second._approval_panel.hasFocus, 5)
        QTest.keyClick(second._approval_panel, Qt.Key.Key_Return)
        until(lambda: second.thread is None)
        assert b.read_bytes() == b"Draft 2\n" and not a.exists()
        assert one.approval_status(x) == "pending" and two.approval_status(y) == "consumed"
        host.select(first.service.store.session_id)
        first._approval_panel.reject()
        until(lambda: first.thread is None)
        assert not a.exists() and "Saved draft 2" not in str(first.service.store.messages())
        assert "Saved draft 2" in str(second.service.store.messages())
        first._set_tool_approval_required(False)
        assert not two.tool_approval_required and not second._tool_approval_required


def record(store, prompt, answer, count, attachments=()):
    from tests.test_native_status import completion
    from app.agent.contracts import AgentRunResult, AgentRunStatus
    turn = store.begin_turn(prompt, processing_scope="local", attachments=attachments)
    result = AgentRunResult(status=AgentRunStatus.COMPLETED, assistant_text=answer,
        steps=1, capability_calls=0, protocol_failures=0, model_requests=1,
        completion_history=(completion(input=count, cached=40),))
    store.finish_turn(turn, result, answer)


def test_archive_restart_without_replay_and_directory_isolation(tmp_path):
    from app.ui.observability import usage
    path = tmp_path / "conversation.json"
    first = ConversationStore(path)
    a, b = tmp_path / "notes", tmp_path / "guide"
    a.mkdir()
    b.mkdir()
    other = first.open_thread()
    other.set_working_directory(a)
    record(other, "Project timeline", "Monday", 100)
    previous = other.session_id
    assert other.rename_session(previous, "Project dates")
    other.new_session(preserve_history=True, directory=b)
    second = other.session_id
    other.begin_turn("Interrupted", processing_scope="local")
    restarted = ConversationStore(path)
    assert {row["session_id"] for row in restarted.thread_catalog()} == {previous, second}
    restored = restarted.open_thread(previous)
    assert restored.working_directory == str(a)
    assert restored.thread_summary()["title"] == "Project dates"
    assert usage(restored) == ("120 · 1/1 requests", "40.0% · 40 tokens")
    unknown = restarted.open_thread(second)
    assert not unknown.pending_turn() and unknown.working_directory == str(b)
    assert unknown.thread_summary()["status"] == "internal_failure"
    assert "Monday" not in str(unknown.messages())
    assert "Interrupted" not in str(restored.messages())
    assert "Unavailable" in usage(unknown)
    with pytest.raises(TurnHistoryError):
        restored.restore_session(second)
    assert first.messages() == []


@pytest.mark.parametrize("count, text", [(0, "0"), (999, "999"), (1000, "1k"), (32_400, "32k"), (108_066, "108k"),
                                         (999_499, "999k"), (999_500, "1m"), (999_000_000, "999m"),
                                         (2_000_000_000, "2b")])
def test_inspector_token_counts_are_abbreviated(count, text):
    from types import SimpleNamespace
    from app.ui.observability import usage
    stats = dict(usage_requests=0, model_requests=0, total_tokens=None, cache_hit_rate=82.6, cache_cached_tokens=count)
    assert usage(SimpleNamespace(status_snapshot=lambda: stats))[1] == f"82.6% · {text} tokens"


def test_compact_inspector_and_selected_usage(tmp_path):
    from app.ui.observability import UNKNOWN
    project = tmp_path / "Field notes"
    project.mkdir()
    (project / "guide.txt").write_text("Open the guide.")
    with desktop(tmp_path) as owner:
        host = owner.threads
        first = owner.window
        first._select_directory(project)
        first_id = first.service.store.session_id
        first.input.setPlainText("Keep the original workspace draft")
        host.new_thread()
        second = owner.window
        assert second.service.selected_directory == project
        store = second.service.store
        reference = store.attachment_store.import_file(project / "guide.txt", conversation_id=store.session_id)
        with pytest.raises(AttachmentError):
            first.service.store.check_new_attachments((reference,))
        record(store, "Installation steps", "Open the guide.", 200, (reference,))
        host.refresh()
        second_id = second.service.store.session_id
        host.release_current()
        until(lambda: len(host.views) == 1)
        host.select(second_id)
        second = owner.window
        fields = host.right.fields
        assert list(fields) == ["Runtime", "Active", "CPU", "RAM", "Storage", "Review", "Cache hits", "Sources"]
        assert fields["Cache hits"].text().startswith("20.0%")
        assert fields["Sources"].text() == "guide.txt"
        host.select(first_id)
        assert owner.window is first and fields["Cache hits"].text() == UNKNOWN
        assert "guide.txt" not in fields["Sources"].text()
        host.select(second_id)
        assert fields["Cache hits"].text().startswith("20.0%")
        assert host.left.height() == second.workspace_layout.parentWidget().height()
        shot(owner, "both-panels")
        owner.window.window().resize(860, 670)
        QTest.qWait(120)
        assert host.left.isVisible() and not host.right.isVisible()
        second.inspect_button.click()
        assert host.right.isVisible() and not host.left.isVisible()
        assert second.composer.width() <= second.workspace_layout.parentWidget().width() - host.right.width()
        panel = host.right
        panel.grab()
        assert panel.height() < second.height()
        glass = panel._glass
        assert glass[1].width() <= panel.width() // 4
        panel.refresh.click()
        panel.grab()
        assert panel._glass is glass
        panel.invalidate_background()
        assert panel._glass is None
        panel.grab()
        assert panel._glass is not glass
        shot(owner, "compact")


def test_side_panels_follow_font_and_theme(tmp_path):
    from PySide6.QtWidgets import QWidget
    with desktop(tmp_path) as owner:
        host = owner.threads
        host.left.populate([("Finished", [("c", "Three", "Completed", False, None)])], None)

        def families():
            roots = (host.left, host.right, owner.window.thread_brand)
            return {item.font().family() for root in roots for item in (root, *root.findChildren(QWidget))}

        theme = owner.window.theme_controller
        assert families() == {"Saira"}
        theme.select("conformist", persist=False)
        assert theme.family != "Saira" and families() == {theme.family}
        theme.select_font("lora", persist=False)
        assert families() == {"Lora"}
        # The panels keep the chosen font when they move to another thread.
        first = owner.window
        send(owner, "Keep the font")
        host.new_thread()
        assert owner.window is not first and families() == {"Lora"}
        owner.window.theme_controller.select_font("theme", persist=False)
        owner.window.theme_controller.select("original", persist=False)
        assert families() == {"Saira"}
        first.inference.local.release.set()
        until(lambda: first.thread is None, 5)


def test_sidebar_leaves_the_wallpaper_untouched(tmp_path):
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QPixmap, QRegion
    from PySide6.QtWidgets import QWidget
    with desktop(tmp_path) as owner:
        sidebar = owner.threads.left
        image = QPixmap(sidebar.size())
        image.fill(Qt.GlobalColor.transparent)
        sidebar.render(image, QPoint(), QRegion(), QWidget.RenderFlag(0))
        assert image.toImage().pixelColor(sidebar.rect().center()).alpha() == 0


def test_real_composition_credential_policy_and_reopen(tmp_path, monkeypatch):
    from app import startup
    from app.settings.paths import RuntimePaths
    from app.vault.credentials import CredentialPolicy
    from tests.test_openai_phase1 import config
    import app.vault.logging
    root = tmp_path / "installation"
    paths = RuntimePaths(root, root / "config", root / "models", root / "state")
    paths.ensure_directories()
    manager = ProfileManager(root)
    password = b"synthetic test password 2027!"
    manager.create(tmp_path / "vault", encrypted=True, password=password)
    monkeypatch.setattr(startup, "PATHS", paths)
    monkeypatch.setattr(startup, "load_cloud_config", config)
    monkeypatch.setattr(startup, "load_model_config", lambda: None)
    monkeypatch.setattr(app.vault.logging, "configure_profile_logging", lambda session: None)
    flags = AgentFeatureConfig(filesystem_stat_enabled=True)
    try:
        main, _, error, engine = startup.build_application(profile_session=manager.session, agent_config_override=flags)
        assert main and main.agent_runtime and not error
        child, _, error, second = main.open_thread()
        assert child and not error and child.inference is not main.inference
        assert main.agent_runtime.executor is child.agent_runtime.executor
        assert child.skill_registry is main.skill_registry
        assert child.memory is main.memory and main.owns_memory and not child.owns_memory
        assert "thread.open" in main.agent_runtime.registry.enabled_names
        assert "thread.open" not in main.agent_capabilities  # Offered only once a Desktop view is attached.
        assert main.agent_runtime.thread_access is not child.agent_runtime.thread_access
        assert child.agent_runtime.approval_manager is not main.agent_runtime.approval_manager
        connection = engine.connection_id
        provider = engine.credential_provider
        provider.configure(connection, CredentialPolicy.SAVED)
        provider.save(connection, "synthetic-only", consent=True)
        for instance in (engine, second):
            assert instance.credential_provider.begin(connection) and instance.cloud_has_api_key
        assert engine.cloud._rate_pacer is second.cloud._rate_pacer
        assert engine.cloud._prompt_cache_namespace != second.cloud._prompt_cache_namespace
        provider.delete_saved(connection)
        assert not engine.cloud_has_api_key and not second.cloud_has_api_key
        identity = child.store.session_id
        with pytest.raises(TurnHistoryError):
            main.open_thread(identity)
        assert child.store.rename_session(identity, "Durable draft")
        manager.lock()
        assert not main.memory._thread.is_alive() and not main.memory.settings.enabled
        manager.unlock(password)
        reopened, _, _, _ = startup.build_application(profile_session=manager.session, agent_config_override=flags)
        assert any(row["title"] == "Durable draft" for row in reopened.store.thread_catalog())
        restored, _, _, _ = reopened.open_thread(identity)
        assert restored.store.session_id == identity and not restored.pending_task
    finally:
        manager.lock()


def test_six_desktop_threads_write_independently(tmp_path, monkeypatch):
    from threading import Event, Lock
    from app.capabilities.filesystem_write_text import FilesystemWriteTextCapability
    from app.execution.audit import CallLifecycleState

    original = FilesystemWriteTextCapability.execute
    release, lock, entered = Event(), Lock(), set()

    def hold(self, arguments, context):
        with lock:
            entered.add(context.session_id)
        assert release.wait(45)
        return original(self, arguments, context)

    # Creating six real Qt views can exceed the normal three-second file
    # deadline. Only the test barrier needs this additional time.
    monkeypatch.setattr(FilesystemWriteTextCapability, "timeout_seconds", 50)
    monkeypatch.setattr(FilesystemWriteTextCapability, "execute", hold)
    with desktop(tmp_path, tools=True, encrypted=True) as owner:
        views = []
        owner.window._set_tool_approval_required(False)
        root = owner.manager.application_root.parent
        try:
            for number in range(1, 7):
                if views:
                    owner.threads.new_thread()
                view = owner.window
                views.append(view)
                view.notifications.enabled = False
                view.follow_up_toggle.setChecked(False)
                target = root / f"notes-{number}.txt"
                view.input.setPlainText(f'Write text to "{target}":\nDraft {number}')
                view.submit()
            until(lambda: len(entered) == 6, 15)
            shared = views[0].service.agent_runtime.executor
            assert all(view.service.agent_runtime.executor is shared for view in views)
            assert entered == {view.service.store.session_id for view in views}
            assert len(shared.journal.records) == 6
            assert all(row.state == CallLifecycleState.RUNNING for row in shared.journal.records)
        finally:
            release.set()
        until(lambda: all(view.thread is None for view in views), 15)
        for number, view in enumerate(views, 1):
            assert (root / f"notes-{number}.txt").read_bytes() == f"Draft {number}\n".encode()
            assert len(view.service.store.turns()[0].settled_calls) == 1
        assert all(row.state == CallLifecycleState.COMPLETED for row in shared.journal.records)


def test_shared_executor_queues_conflicting_calls(tmp_path):
    from threading import Thread
    from tests.test_tool_queue import Probe, ask
    first = agent_for(tmp_path, 1, None)
    second = agent_for(tmp_path, 2, first)
    blocking = Probe(tmp_path / "shared.txt", hold=True)
    waiting = Probe(blocking.path)
    a, b = blocking.prepare("first"), waiting.prepare("second")
    result = []
    worker = Thread(target=lambda: result.append(first.executor.executor.execute(a, ask(a))))
    follower = Thread(target=lambda: result.append(second.executor.executor.execute(b, ask(b))))
    try:
        worker.start()
        assert blocking.started.wait(2), result
        follower.start()
        assert waiting.queued.wait(2)
        assert not waiting.execution_count
    finally:
        blocking.release.set()
        worker.join(3)
        if follower.ident is not None:
            follower.join(3)
        second.shutdown()
        assert not first.executor.executor.snapshot.shutdown
        first.shutdown()
    assert len(result) == 2 and all(r.success for r in result)
    assert waiting.execution_count == 1


def test_reopen_long_thread_pages_display_and_keeps_full_context(tmp_path):
    from tests.test_paged_history import stored_dialogue

    with desktop(tmp_path, encrypted=True) as owner:
        host = owner.threads
        store = host.root.store.open_thread()
        messages = stored_dialogue(26)
        store._commit(store._conversation.model_copy(update={"messages": messages}))
        key = store.session_id
        host.reload_catalog()
        host.select(key)
        view = owner.window
        assert view.service.store.session_id == key
        assert not view.inference.local.inputs

        def shown():
            return [str(band._content) for band in view.chat._messages]

        assert shown() == [m.content for m in messages[-6:]]
        assert view.earlier_messages.isVisible()
        # A non-chat update can advance the revision between page reads.
        current = view.service.store
        current._commit(current._conversation.model_copy(deep=True))
        view.input.setPlainText("Unsaved draft")
        view.earlier_messages.click()
        until(lambda: view.thread is None)
        assert shown() == [m.content for m in messages[-12:]]
        host.select(host.root.store.session_id)
        host.select(key)
        assert owner.window is view and view.input.toPlainText() == "Unsaved draft"
        assert shown() == [m.content for m in messages[-12:]]
        send(owner, "Continue this thread")
        view.inference.local.release.set()
        until(lambda: view.thread is None)
        assert "Message 0." in view.inference.local.inputs[0]
        assert len(view.service.store.visible_messages()) == len(messages) + 2
        for count in (18, 24, 26):
            view.earlier_messages.click()
            until(lambda: view.thread is None)
            assert shown()[:-2] == [m.content for m in messages[-count:]]
        assert not view.earlier_messages.isVisible()


def test_warehouse_subject_visible_while_local_title_and_reply_are_pending(tmp_path, monkeypatch):
    from threading import Event
    from app.inference.summary_request import summary_token_limit
    from tests.test_conversation_titles import WAREHOUSE_REQUEST

    started, release = Event(), Event()
    reply = Independent.respond

    def respond(self, messages):
        if summary_token_limit() is None:
            return reply(self, messages)
        started.set()
        assert release.wait(15)
        return '{"title":"existing personal files"}'

    monkeypatch.setattr(Independent, "supports_local_titles", True, raising=False)
    monkeypatch.setattr(Independent, "respond", respond)
    with desktop(tmp_path, encrypted=True) as owner:
        host = owner.threads
        host.new_thread()
        view = owner.window
        view.follow_up_toggle.setChecked(False)
        view.input.setPlainText(WAREHOUSE_REQUEST)
        view.submit()
        key = view.service.store.session_id
        try:
            until(lambda: started.is_set() and host.records[key].get("preview") == "Build warehouse simulat…")
            current = host.left.items.currentItem()
            assert "Build warehouse simulat…" in current.data(Qt.ItemDataRole.AccessibleTextRole)
            assert not view.inference.local.inputs
        finally:
            release.set()
        until(lambda: host.records[key]["named"] and view.runtime.partial_text)
        assert host.records[key]["title"] == "Build warehouse simulat…"
        view.inference.local.release.set()
        until(lambda: view.thread is None)


def test_contextual_local_name_preserves_history(tmp_path, monkeypatch):
    from app.inference.summary_request import summary_token_limit

    calls = []
    reply = Independent.respond
    def respond(self, messages):
        if summary_token_limit() is None:
            return reply(self, messages)
        calls.append((summary_token_limit(), messages))
        return '{"title":"Missing calendar entries"}'

    monkeypatch.setattr(Independent, "supports_local_titles", True, raising=False)
    monkeypatch.setattr(Independent, "respond", respond)
    with desktop(tmp_path, encrypted=True) as owner:
        host = owner.threads
        host.new_thread()
        prompt = "I have a question for you. Why are my calendar events disappearing after sync?"
        view = send(owner, prompt)
        key = view.service.store.session_id
        assert len(calls) == 1
        until(lambda: host.records[key]["named"])
        assert view.thread.isRunning() and host.records[key]["title"] == "Missing calendar entries"
        view.inference.local.release.set()
        until(lambda: view.thread is None and host.records[key]["named"])
        assert host.records[key]["title"] == "Missing calendar entries"
        assert calls[0][0] == 64 and [m["content"] for m in calls[0][1][1:]] == [prompt]
        assert len(calls) == 1 and len(view.inference.local.inputs) == 1
        messages = view.service.store.messages()
        assert view.service.store.rename_session(key, "My custom name")
        host.refresh()
        assert host.records[key]["title"] == "My custom name"
        assert view.service.store.messages() == messages
        assert len(view.inference.local.inputs) == 1


def test_archived_title_arrives_after_workspace_change_without_reordering(tmp_path, monkeypatch):
    from threading import Event
    from app.conversation.titles import ConversationTitles

    release = Event()
    generate = ConversationTitles._generate

    def delayed(self, *args, **kwargs):
        if release.wait(20):
            generate(self, *args, **kwargs)

    monkeypatch.setattr(ConversationTitles, "_generate", delayed)
    with desktop(tmp_path, encrypted=True) as owner:
        host = owner.threads
        show_finished(host)
        owner.window.input.setPlainText("Keep the first draft")
        host.new_thread()
        view = send(owner, "Explain [cloud costs](https://example.test/guide)")
        key = view.service.store.session_id
        try:
            view.inference.local.release.set()
            until(lambda: view.thread is None)
            assert not host.records[key]["named"]
            project = tmp_path / "Research"
            project.mkdir()
            view.service.new_session(preserve_history=True, directory=project)
            view._show_new_scope()
            new = view.service.store.session_id
            order = thread_groups(host)
            assert new not in order["Active"] and key in order["Active"]
        finally:
            release.set()
        until(lambda: host.records[key]["named"], 5)
        assert host.records[key]["title"] == "Explain cloud costs"
        assert not host.records[new]["named"] and thread_groups(host) == order
        host.left.search.setText("research")
        assert not thread_groups(host)
        host.left.search.clear()
        before = host.records[key]["updated_at"]
        host.select(key)
        assert owner.window.service.store.session_id == key
        assert host.records[key]["updated_at"] == before and thread_groups(host) == order
        host.release_current()
        until(lambda: all(v.service.store.session_id != key for v in host.views))
        assert host.records[key]["updated_at"] == before and thread_groups(host) == order


def test_search_release_and_continue_encrypted_thread(tmp_path):
    with desktop(tmp_path, encrypted=True) as owner:
        host = owner.threads
        owner.window.input.setPlainText("Keep the first draft")
        host.new_thread()
        original = send(owner, "Review field manual")
        key = original.service.store.session_id
        original.inference.local.release.set()
        until(lambda: original.thread is None)
        assert original.service.store.rename_session(key, "Field manual")
        host.set_finished(key, True)
        host.left.search.setText("manual")
        assert sum(not host.left.items.item(i).isHidden() for i in range(host.left.items.count())) == 1
        toggle = host.left.items.itemWidget(host.left.finished_header)
        toggle.click()
        assert sum(not host.left.items.item(i).isHidden() for i in range(host.left.items.count())) == 2
        toggle.click()
        assert owner.window is original and host.left.items.currentItem().isHidden()
        toggle.click()
        assert host.left.items.currentItem().isSelected()
        host.release_current()
        until(lambda: len(host.views) == 1)
        assert key in host.records
        host.select(key)
        restored = owner.window
        assert restored is not original and restored.service.store.session_id == key
        assert not restored.inference.local.inputs
        assert restored.service.store.thread_summary()["title"] == "Field manual"
        send(owner, "Continue this review")
        assert "Review field manual" in restored.inference.local.inputs[0]
        assert "Draft 2 is ready" in restored.inference.local.inputs[0]
        restored.inference.local.release.set()
        until(lambda: restored.thread is None)


def test_portable_pin_excludes_thread_views():
    from app.portable import frozen_source
    assert frozen_source.REVISION == "afff027dff93a0eaec1c0efbe8beaaf65dcca838"
    assert frozen_source.SOURCE_SHA256 == "e81e16bc8eb91168a87f7c79c3661cd0a99c6401d59e34f788fbfb4827cc775a"


def test_workstation_demands_explicit_checkpoint_resume(checkpoint_setup, monkeypatch):
    from app.state.storage import JsonStore
    from app.ui.main_window import MainWindow
    from app.ui.threads import ThreadCoordinator
    from tests.test_auto_compaction import Crash, OBJECTIVE, RunStore, Script, operations

    app = QApplication.instance() or QApplication([])
    make, root, project, policy = checkpoint_setup
    replies = operations(project, 12)
    path = root / "state" / "conversation.json"

    def compose(outputs):
        adapter = Script(outputs)
        adapter.context_length = 10000
        agent, _, _ = make(model=adapter)
        service = ConversationService(adapter, ConversationStore(path, preserve_pending=True), agent_runtime=agent,
            portable_root=root, allowed_read_roots=(project,), host_access_policy=policy)
        service.workstation_thread = True
        return service

    interrupted = compose(replies)
    save = RunStore.save_continuation
    committed = []

    def crash(store, value, **options):
        save(store, value, **options)
        if len(value.checkpoints) == 2:
            committed.append(len(store.record.nodes))
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(RunStore, "save_continuation", crash)
        with pytest.raises(Crash):
            interrupted.run(OBJECTIVE)
    interrupted.shutdown()
    restarted = compose(replies[committed[0]:])
    monkeypatch.setattr(MainWindow, "_load_tool_approval_required", lambda _: False)
    prefs = JsonStore(root / "state" / "preferences.json")
    window = MainWindow(restarted, "Synthetic", preferences_store=prefs, semantic_progress_enabled=False)
    owner = ProfileApplication(app, root, None)
    owner.window = window
    owner.runtime = window.runtime
    owner.enable_tray(Tray())
    window.shutdown_completed.connect(owner._shutdown_completed)
    owner.threads = ThreadCoordinator(owner, prefs)
    try:
        window.resize(1360, 800)
        window.show()
        QTest.qWait(150)
        assert restarted.pending_task and not restarted.inference.requests and not window.thread
        assert owner.threads.resume.isVisible()
        window.input.setPlainText("New operation")
        window.submit()
        assert not window.thread and not restarted.inference.requests
        window.input.clear()
        owner.threads.resume.click()
        until(lambda: window.thread is None)
        assert len(restarted.store.turns()) == 1
        assert restarted._turn_result.capability_calls == 24
        assert restarted.store.visible_messages()[-1].content == "Finished every ordered step and preserved all sources."
    finally:
        owner.request_quit()
        until(lambda: window._close_complete)
        owner.shutdown()
        app.removeEventFilter(owner)
        app.aboutToQuit.disconnect(owner.shutdown)
        window.deleteLater()
        owner.deleteLater()
        app.processEvents()
