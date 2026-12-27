"""Chats that are never saved, and the list of what is remembered. Synthetic data only."""
import json
import os

import pytest

pytest.importorskip("PySide6")
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMenu, QPushButton

from app.memory import facts as notes
from app.memory.recall import ConversationMemory
from app.settings.memory import MemorySettings
from app.state.storage import JsonStore
from app.vault.profiles import ProfileManager
from app.vault.temporary import MAX_BYTES, TemporarySession, temporary_conversation
from app.vault.types import QuotaExceeded, RecordWrite, VaultError, VaultLocked
from tests.test_threads import desktop, right_click, send, shot, until  # noqa: F401

SECRET = "The surprise party for Zsigmond is on Friday."


def on_disk(root, text):
    """Files below root that contain the text, readable or not."""
    found = []
    for path in root.rglob("*"):
        try:
            if path.is_file() and any(text.encode(code) in path.read_bytes() for code in ("utf-8", "utf-16-le")):
                found.append(path)
        except PermissionError:
            assert path.name == ".lease" and path.stat().st_size == 1  # Held open by the profile.
    return found


def say(owner, text):
    view = send(owner, text)
    view.inference.local.release.set()
    until(lambda: view.thread is None)
    return view


def menu_of(host, identity):
    host.left.moved.clear()
    right_click(host.left, identity)
    menu = next(menu for menu in host.left.findChildren(QMenu) if menu.isVisible())
    menu.close()
    return menu


def test_storage_behaves_like_a_profile_and_ends_with_the_chat():
    session = TemporarySession()
    path = session.storage_path("state")
    with session.operation() as store:
        store.write_batch([RecordWrite("a/one", b"1", retained=False), RecordWrite("a/owner", b"2", references=("a/one",))])
        assert store.list_paths() == ("a/one", "a/owner") and store.read("a/one") == b"1"
        with pytest.raises(VaultError):
            store.write_batch([RecordWrite("a/lost", b"3", references=("a/none",))])
        with pytest.raises(VaultError):
            store.write_batch([RecordWrite("a/loose", b"3", retained=False)])
        store.delete(("a/owner",))
        assert store.list_paths() == ()  # Nothing owns it anymore.
        before = store.available_personal_record_slots()
        assert before > 0
    session.lock()
    session.lock()
    with pytest.raises(VaultLocked):
        (path / "x.json").exists()
    assert not session._vault._records


def test_storage_is_bounded(monkeypatch):
    monkeypatch.setattr("app.vault.temporary.MAX_BYTES", 10)
    session = TemporarySession()
    with session.operation() as store:
        store.put("a", b"12345")
        with pytest.raises(QuotaExceeded):
            store.put("b", b"123456")
        assert store.list_paths() == ("a",)
    assert MAX_BYTES >= 512 * 1024 * 1024  # Room for the largest attachment.


def test_attachments_of_a_temporary_chat_never_reach_the_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = temporary_conversation(TemporarySession())
    reference = store.attachment_store.import_bytes(SECRET.encode(), name="plan.txt", draft=True)
    turn = store.begin_turn(SECRET, attachments=(reference,))
    assert turn and SECRET in store.messages()[0]["content"]
    with store.attachment_store.open(reference) as stream:
        assert stream.read() == SECRET.encode()
    assert on_disk(tmp_path, "Zsigmond") == []


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_temporary_chat_leaves_nothing_behind(tmp_path, encrypted):
    with desktop(tmp_path, encrypted=encrypted, remember=lambda store: ConversationMemory(store, MemorySettings())) as owner:
        host, first = owner.threads, owner.window
        control = first.temporary_control
        assert control.isVisible() and not control.button.isChecked() and not control.note.isVisible()
        # It has to be above the glass pane, which covers this part of the window.
        layers = first.composer.parentWidget().children()
        assert layers.index(control) > layers.index(first.bottom_glass)
        shot(owner, "new-chat")
        first.input.setPlainText("Zsigmond draft")
        control.button.click()
        view = owner.window
        assert view is not first and view.service.temporary is not None
        # What was typed moves along instead of staying in a chat that is saved.
        assert view.input.toPlainText() == "Zsigmond draft" and first.input.toPlainText() == ""
        assert view.temporary_control.button.isChecked() and view.temporary_control.note.isVisible()
        shot(owner, "temporary-new")
        assert view.service.memory is None and view.service.titles is None
        assert view.memory_toggle.isChecked()  # The profile's choice stays visible and can still be changed.
        say(owner, SECRET)
        identity = view.service.store.session_id
        assert not view.temporary_control.isVisible()
        row = next(row for _, rows in host.left.signature[0] for row in rows if row.identity == identity)
        assert row.temporary and not row.can_finish and "surprise party" in row.title
        shot(owner, "temporary-chat")
        # Other places neither see nor reach it.
        assert identity not in {item["thread_id"] for item in host.session.snapshot()["threads"]}
        with pytest.raises(Exception, match="unavailable"):
            host.open_for_client(identity)
        assert identity not in {item["session_id"] for item in host.root.store.thread_catalog()}
        host.new_thread()
        assert owner.window.service.temporary is None
        host.unread.add(identity)
        host.toggle_pin(first.service.store.session_id)
        host.save()
        assert identity not in json.dumps(host.state.load())
        host.root.memory._refresh(None, 5)
        assert not host.root.memory._index.has("local")
        # It can be opened again until it is ended.
        host.select(identity)
        assert owner.window is view and SECRET in view.service.store.messages()[0]["content"]
        menu = menu_of(host, identity)
        assert [action.text() for action in menu.actions()] == ["End and erase"]
        menu.actions()[0].trigger()
        until(lambda: view not in host.views, 10)
        assert owner.window is not view and owner.window.service.temporary is None and identity not in host.records
        assert not view.service.temporary._vault._records
        assert on_disk(tmp_path, "Zsigmond") == []


def test_locking_the_profile_erases_temporary_chats(tmp_path):
    with desktop(tmp_path) as owner:
        owner.window.temporary_control.button.click()
        view = say(owner, SECRET)
        storage = view.service.temporary
        assert storage._vault._records
        view.personal_profile_page.transition_requested.emit(owner.manager.lock)
        until(lambda: not owner.manager.active and owner.threads is None, 10)
        assert not storage._vault._records and on_disk(tmp_path, "Zsigmond") == []


def test_the_switch_goes_back_and_blank_chats_are_reused(tmp_path):
    with desktop(tmp_path) as owner:
        host, first = owner.threads, owner.window
        first.temporary_control.button.click()
        blank = owner.window
        host.new_thread()
        assert owner.window is first  # A new thread is never the blank temporary one.
        first.temporary_control.button.click()
        assert owner.window is blank and len(host.views) == 2
        blank.temporary_control.button.click()
        assert owner.window is first and blank.temporary_control.button.isChecked()


def test_a_running_temporary_chat_is_not_ended_and_opens_no_saved_thread(tmp_path):
    from app.ui.threads import ThreadOpenError
    with desktop(tmp_path) as owner:
        host = owner.threads
        owner.window.temporary_control.button.click()
        view = send(owner, SECRET)
        identity = view.service.store.session_id
        assert not menu_of(host, identity).actions()[0].isEnabled()
        host.end_temporary(identity)
        assert view in host.views and not view._closing
        with pytest.raises(ThreadOpenError, match="temporary"):
            host._open_beside(view, "Title", "Instructions")
        view.inference.local.release.set()
        until(lambda: view.thread is None)


def test_the_list_shows_facts_opens_their_chat_and_forgets(tmp_path):
    dog, tea = "The user has a dog called Mr. Bean.", "The user prefers green tea in the morning."
    said = {"My dog is called Mr. Bean.": ("about", dog), "I prefer green tea in the morning.": ("preference", tea)}

    def read(messages, schema, *, cancellation=None):
        given = json.loads(messages[-1]["content"])["messages"]
        return json.dumps({"notes": [{"message": item["message"], "kind": said[item["text"]][0],
                                      "text": said[item["text"]][1], "replaces": []}
                                     for item in given if item["text"] in said]}), 50
    remember = lambda store: ConversationMemory(store, MemorySettings(), facts=tmp_path / notes.DIRECTORY, note_after=0,  # noqa: E731
                                                forgotten=JsonStore(tmp_path / "forgotten.json"))
    with desktop(tmp_path, remember=remember) as owner:
        host, memory = owner.threads, owner.threads.root.memory
        for text in said:
            view = say(owner, text)
            host.new_thread()
        source = view.service.store.session_id
        memory.recall("Hello", session_id="new", scope="local", directory=None, read=read)
        until(lambda: len(memory.facts()) == 2, 10)
        window = owner.window
        window.settings_button.click()
        assert window.memory_list_button.isEnabled()
        window.memory_list_button.click()
        dialog = window.memory_list
        shown = lambda: [label.text() for label in dialog.area.widget().findChildren(type(dialog.notice))  # noqa: E731
                         if label.text() in (dog, tea)]
        assert shown() == [tea, dog]
        if target := os.getenv("ORSI_THREAD_SHOTS"):
            QTest.qWait(300)
            assert dialog.grab().save(target + "/memory-list.png")
            window.settings_panel.pages.currentWidget().ensureWidgetVisible(window.memory_list_button)
        shot(owner, "memory-settings-row")
        dialog.search.setText("DOG")
        assert shown() == [dog]
        dialog.area.widget().findChild(QPushButton, "memoryForget").click()
        assert shown() == [] and dialog.area.widget().findChild(type(dialog.notice), "memoryEmpty") is not None
        dialog.search.clear()
        assert shown() == [tea] and [fact["text"] for fact in memory.facts()] == [tea]
        dialog.area.widget().findChild(QPushButton, "memorySource").click()
        assert owner.window.service.store.session_id == source and not window.settings_panel.isVisible()


def test_real_composition_keeps_everything_of_a_temporary_chat_in_memory(tmp_path, monkeypatch):
    from app import startup
    from app.settings.paths import RuntimePaths
    from app.settings.agent import AgentFeatureConfig
    from tests.test_openai_phase1 import config
    import app.vault.logging
    root = tmp_path / "installation"
    paths = RuntimePaths(root, root / "config", root / "models", root / "state")
    paths.ensure_directories()
    manager = ProfileManager(root)
    manager.create(tmp_path / "profile", encrypted=False)
    monkeypatch.setattr(startup, "PATHS", paths)
    monkeypatch.setattr(startup, "load_cloud_config", config)
    monkeypatch.setattr(startup, "load_model_config", lambda: None)
    monkeypatch.setattr(app.vault.logging, "configure_profile_logging", lambda session: None)
    flags = AgentFeatureConfig(filesystem_stat_enabled=True)
    try:
        main, _, error, _ = startup.build_application(profile_session=manager.session, agent_config_override=flags)
        assert main and not error
        with pytest.raises(Exception):
            startup.build_application(profile_session=manager.session, agent_config_override=flags, temporary=True)
        chat, _, error, _ = main.open_thread(temporary=True)
        assert chat and not error and chat.agent_runtime.executor is main.agent_runtime.executor
        assert chat.memory is None and chat.profile_memory is main.memory and chat.titles is None
        # Runs keep what was said for recovery. Theirs must stay in memory too.
        runs = chat.agent_runtime._run_store_factory("0" * 32)
        assert runs.store.path.session is chat.temporary
        identity = chat.store.session_id
        assert not chat.workspace_switch_settings.keep_chat_on_workspace_change
        chat.select_directory(tmp_path)  # This would archive another chat and open a new one.
        assert chat.store.session_id == identity
        chat.store.begin_turn(SECRET)
        assert SECRET in chat.store.messages()[0]["content"]
        assert on_disk(tmp_path, "Zsigmond") == []
        manager.lock()
        assert not chat.temporary._vault._records
    finally:
        manager.lock()
