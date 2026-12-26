"""Another client works on the same threads as the window. Synthetic data, no provider, no network."""
from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from time import monotonic, sleep

import pytest
from shiboken6 import isValid

from app.session.events import EventLog, SessionError
from tests.test_threads import desktop, send
from tests.test_workstation import QTest, until


def client(call, *args, **kwargs):
    """Call from another thread, as a server would, while the application keeps running."""
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, *args, **kwargs)
        until(future.done, 15)
        return future.result()


def refused(call, *args, **kwargs):
    with pytest.raises(SessionError) as error:
        client(call, *args, **kwargs)
    return error.value.code


def row(session, thread_id):
    return next(item for item in client(session.snapshot)["threads"] if item["thread_id"] == thread_id)


def replay(rows, texts, events):
    """What a client shows after applying events to its snapshot."""
    for event in events:
        if event.kind in ("settings", "step"):
            continue
        key = event.data["thread_id"]
        if event.kind == "thread":
            rows[key] = event.data
            if event.data["run"] is None:
                texts.pop(key, None)
        elif event.kind == "removed":
            rows.pop(key, None)
        else:
            texts[key] = event.data.get("replace", texts.get(key, "") + event.data.get("append", ""))


def view_of(owner, thread_id):
    return owner.threads._live()[thread_id]


def test_events_replay_in_order_and_report_gaps():
    log = EventLog(max_events=3)
    start = log.cursor
    for number in range(3):
        log.publish("thread", {"number": number})
    events = log.read(start)
    assert [event.data["number"] for event in events] == [0, 1, 2]
    assert [event.data["number"] for event in log.read(events[0].cursor)] == [1, 2]
    assert log.read(log.cursor) == () and log.read(start, limit=1) == events[:1]
    log.publish("thread", {"number": 3})
    future = f"{log.generation}.99"
    for cursor in (start, EventLog().cursor, future, f"{log.generation}.-1", f"{log.generation}.²", "", None, 5):
        with pytest.raises(SessionError) as error:
            log.read(cursor)
        assert error.value.code == "gap"


def test_events_are_bounded_by_size_and_a_slow_reader_blocks_nobody():
    log = EventLog(max_chars=1000)
    slow = log.cursor
    for _ in range(50):
        log.publish("text", {"replace": "x" * 100})
    assert log._size <= 1000 and len(log._events) < 10
    with pytest.raises(SessionError):
        log.read(slow)
    latest, found = log.cursor, []
    reader = Thread(target=lambda: found.extend(log.read(latest, timeout=10)))
    reader.start()
    log.publish("thread", {"number": 1})
    reader.join(5)
    assert [event.data for event in found] == [{"number": 1}]


def test_closing_the_log_wakes_waiting_readers_and_drops_content():
    log, codes = EventLog(), []

    def wait():
        try:
            log.read(log.cursor, timeout=30)
        except SessionError as error:
            codes.append(error.code)
    reader = Thread(target=wait)
    reader.start()
    sleep(0.05)
    log.publish("removed", {})
    reader.join(5)
    reader = Thread(target=wait)
    reader.start()
    sleep(0.05)
    log.close()
    reader.join(5)
    log.publish("thread", {})
    assert codes == ["closed"] and not log._events


def test_client_follows_a_desktop_run_and_rejoins(tmp_path):
    with desktop(tmp_path) as owner:
        session = owner.threads.session
        before = client(session.snapshot)
        assert before["threads"] == []  # An empty composer is nobody else's business.
        owner.window.input.setPlainText("A private unsent draft")
        assert client(session.snapshot)["threads"] == []
        view = send(owner, "Review the project notes")
        key, turn = view.service.store.session_id, view.runtime.turn
        joined = client(session.snapshot)
        shown = joined["threads"][0]
        assert shown["state"] == "Running" and shown["partial_text"] == view.runtime.partial_text
        assert (shown["run"]["run_id"], shown["run"]["task_id"]) == (turn.run_id, turn.task_id)
        until(lambda: row(session, key)["run"]["turn_id"])
        view.inference.local.observer(view.runtime.partial_text + " Almost done.")
        until(lambda: view.runtime.partial_text.endswith("Almost done."))
        rows, texts = {}, {}
        replay(rows, texts, session.events.read(before["cursor"]))
        now = client(session.snapshot)["threads"][0]
        assert texts == {key: now.pop("partial_text")} and now.pop("steps") == [] and rows == {key: now}
        added = [event.data for event in session.events.read(joined["cursor"]) if event.kind == "text"]
        assert [item.get("append") for item in added] == [" Almost done."]
        assert view.runtime.turn is turn
        view.inference.local.release.set()
        until(lambda: view.runtime.turn is None)
        replay(rows, texts, session.events.read(before["cursor"]))
        assert rows[key]["run"] is None and rows[key]["state"] == "Completed" and not texts
        page = client(session.history, key)
        assert [(item["role"], item["content"]) for item in page["messages"]] == [
            ("user", "Review the project notes"), ("assistant", "Draft 1 is ready.")]
        assert page["messages"][0]["turn_id"] and page["next_cursor"] is None
        assert "unsent draft" not in str(list(session.events._events))


def test_client_start_is_sent_once_and_leaves_the_desktop_alone(tmp_path):
    with desktop(tmp_path) as owner:
        session, first = owner.threads.session, owner.window
        first.input.setPlainText("Keep my unsent draft")
        generation = session.events.generation
        started = client(session.start, "Plan the release", request_id="request-one", generation=generation)
        assert client(session.start, "Plan the release", request_id="request-one",
                      generation=generation) == dict(started, repeated=True)
        assert refused(session.start, "Something else", request_id="request-one", generation=generation) == "conflict"
        view = view_of(owner, started["thread_id"])
        until(lambda: view.runtime.partial_text)
        assert owner.window is first and first.input.toPlainText() == "Keep my unsent draft"
        assert view.runtime.turn.run_id == started["run_id"] and len(view.inference.local.inputs) == 1
        assert refused(session.start, "One more", request_id="request-two", generation=generation,
                       thread_id=started["thread_id"]) == "busy"
        view.inference.local.release.set()
        until(lambda: started["thread_id"] not in owner.threads._live())  # Unloaded again when it is done.
        assert row(session, started["thread_id"])["state"] == "Completed"
        messages = client(session.history, started["thread_id"])["messages"]
        assert [item["content"] for item in messages] == ["Plan the release", "Draft 2 is ready."]
        # A late retry after the run ended still doesn't send again.
        assert client(session.start, "Plan the release", request_id="request-one", generation=generation)["repeated"]
        assert len(client(session.history, started["thread_id"])["messages"]) == 2


def test_client_continues_a_saved_thread_and_the_visible_one(tmp_path):
    with desktop(tmp_path) as owner:
        session, first = owner.threads.session, owner.window
        generation = session.events.generation
        view = send(owner, "First question")
        view.inference.local.release.set()
        until(lambda: view.runtime.turn is None)
        key = view.service.store.session_id
        first.input.setPlainText("Half a sentence")
        again = client(session.start, "And a follow-up", request_id="request-one", generation=generation, thread_id=key)
        assert again["thread_id"] == key and first.runtime.turn.run_id == again["run_id"]
        until(lambda: first.runtime.turn is None)
        assert first.input.toPlainText() == "Half a sentence"
        assert "And a follow-up" in [str(band._content) for band in first.chat._messages]
        other = client(session.start, "Another thread", request_id="request-two", generation=generation)
        view_of(owner, other["thread_id"]).inference.local.release.set()
        until(lambda: other["thread_id"] not in owner.threads._live())
        saved = client(session.start, "Continue it", request_id="request-three", generation=generation,
                       thread_id=other["thread_id"])
        reopened = view_of(owner, other["thread_id"])
        until(lambda: reopened.inference.local.inputs)
        assert saved["thread_id"] == other["thread_id"] and "Another thread" in reopened.inference.local.inputs[0]
        reopened.inference.local.release.set()
        until(lambda: other["thread_id"] not in owner.threads._live())


def test_cancel_only_reaches_its_own_run(tmp_path):
    with desktop(tmp_path) as owner:
        session = owner.threads.session
        one = client(session.start, "First task", request_id="request-one", generation=session.events.generation)
        two = client(session.start, "Second task", request_id="request-two", generation=session.events.generation)
        views = [view_of(owner, item["thread_id"]) for item in (one, two)]
        until(lambda: all(view.runtime.partial_text for view in views))
        assert refused(session.cancel, one["thread_id"], two["run_id"]) == "stale"
        assert not any(view.runtime.cancelling for view in views)
        assert client(session.cancel, one["thread_id"], one["run_id"])["stopping"]
        assert row(session, one["thread_id"])["state"] == "Stopping"
        assert row(session, two["thread_id"])["state"] == "Running" and not views[1].runtime.cancelling
        views[0].inference.local.release.set()
        until(lambda: views[0].runtime.turn is None)
        assert row(session, one["thread_id"])["state"] == "Cancelled"
        assert refused(session.cancel, one["thread_id"], one["run_id"]) == "stale"
        assert views[1].runtime.turn.run_id == two["run_id"]
        views[1].inference.local.release.set()
        until(lambda: two["thread_id"] not in owner.threads._live())


def test_a_stopped_run_leaves_no_worker_for_garbage_collection(tmp_path):
    with desktop(tmp_path) as owner:
        session = owner.threads.session
        started = client(session.start, "First task", request_id="request-one", generation=session.events.generation)
        view = view_of(owner, started["thread_id"])
        until(lambda: view.runtime.partial_text)
        worker = view.runtime.turn
        assert isValid(worker)
        client(session.cancel, started["thread_id"], started["run_id"])
        view.inference.local.release.set()
        until(lambda: view.runtime.turn is None)
        assert not isValid(worker)  # Python can destroy an object that is left over on any thread.


def test_client_approval_runs_the_exact_operation_once(tmp_path):
    with desktop(tmp_path, tools=True) as owner:
        session, target = owner.threads.session, owner.manager.application_root.parent / "notes-1.txt"
        view = send(owner, f'Write text to "{target}":\nDraft 1')
        until(lambda: view.runtime.pending_approval)
        key, run = view.service.store.session_id, view.runtime.turn.run_id
        review = row(session, key)["approval"]
        assert review["capability"] == "filesystem.write_text" and review["resource"] == str(target)
        assert "Draft 1" in review["preview"]
        assert row(session, key)["approval"] == review  # The deadline doesn't drift between reads.
        assert row(session, key)["state"] == "Awaiting approval" and not target.exists()
        for thread_id, run_id, approval_id in ((key, "0" * 32, review["approval_id"]), (key, run, "0" * 32),
                                               ("missing", run, review["approval_id"])):
            assert refused(session.decide, thread_id, run_id, approval_id, True) == "stale"
        assert refused(session.decide, key, run, review["approval_id"], 1) == "invalid"
        assert view.service.approval_status(review["approval_id"]) == "pending" and not target.exists()
        assert client(session.decide, key, run, review["approval_id"], True)["approved"]
        assert refused(session.decide, key, run, review["approval_id"], False) == "stale"
        until(lambda: view.runtime.turn is None)
        assert target.read_bytes() == b"Draft 1\n" and view._approval_panel is None
        assert row(session, key)["approval"] is None


def test_the_first_decision_wins_between_desktop_and_client(tmp_path):
    with desktop(tmp_path, tools=True) as owner:
        session, target = owner.threads.session, owner.manager.application_root.parent / "notes-1.txt"
        view = send(owner, f'Write text to "{target}":\nDraft 1')
        until(lambda: view.runtime.pending_approval)
        key, run = view.service.store.session_id, view.runtime.turn.run_id
        approval = view.runtime.pending_approval.approval_id
        view._approval_panel.reject()  # The desktop answers while the phone still shows the question.
        assert refused(session.decide, key, run, approval, True) == "stale"
        until(lambda: view.runtime.turn is None)
        assert not target.exists()


def test_expired_review_cannot_be_approved(tmp_path, monkeypatch):
    with desktop(tmp_path, tools=True) as owner:
        session, target = owner.threads.session, owner.manager.application_root.parent / "notes-1.txt"
        view = send(owner, f'Write text to "{target}":\nDraft 1')
        until(lambda: view.runtime.pending_approval)
        key, run = view.service.store.session_id, view.runtime.turn.run_id
        approval = view.runtime.pending_approval.approval_id
        monkeypatch.setattr(view.service.agent_runtime.approval_manager, "_clock", lambda: monotonic() + 100_000)
        assert refused(session.decide, key, run, approval, True) == "stale"
        until(lambda: view.runtime.turn is None)
        assert not target.exists()


def test_client_cannot_answer_what_needs_the_desktop(tmp_path, monkeypatch):
    with desktop(tmp_path) as owner:
        session = owner.threads.session
        ask = dict(request_id="request-one", generation=session.events.generation)
        assert refused(session.start, "Hello", request_id="request-one", generation="old") == "stale"
        assert refused(session.start, "Hello", thread_id="missing", **ask) == "not_found"
        assert refused(session.start, "  ", **ask) == "invalid"
        assert refused(session.start, "Hello", request_id="short", generation=ask["generation"]) == "invalid"
        assert refused(session.history, "missing") == "not_found"
        count = len(owner.threads.views)
        monkeypatch.setattr(type(owner.window.service), "pending_task", property(lambda self: object()))
        assert refused(session.start, "Hello", **ask) == "busy"
        monkeypatch.undo()
        until(lambda: len(owner.threads.views) == count)  # A refused thread isn't left behind.
        assert client(session.snapshot)["threads"] == []
        # A refusal isn't remembered as a sent request.
        started = client(session.start, "Hello", **ask)
        assert not started["repeated"]
        view = view_of(owner, started["thread_id"])
        view.inference.local.release.set()
        until(lambda: started["thread_id"] not in owner.threads._live())


def test_locking_the_profile_ends_every_client(tmp_path):
    with desktop(tmp_path, encrypted=True) as owner:
        session = owner.threads.session
        view = send(owner, "Private question")
        key, run = view.service.store.session_id, view.runtime.turn.run_id
        cursor, codes = session.events.cursor, []

        def follow():
            position = cursor
            try:
                while True:
                    for event in session.events.read(position, timeout=60):
                        position = event.cursor
            except SessionError as error:
                codes.append(error.code)
        reader = Thread(target=follow)
        reader.start()
        owner.transition(owner.manager.lock)
        until(lambda: not reader.is_alive(), 10)
        assert codes == ["closed"] and owner.threads is None
        assert not session.events._events and not session._rows and not session._texts and not session._started
        for call, values in ((session.snapshot, ()), (session.history, (key,)), (session.cancel, (key, run)),
                             (session.decide, (key, run, "approval", True))):
            assert refused(call, *values) == "closed"


def test_a_call_that_never_ran_stays_undone(tmp_path, monkeypatch):
    import app.session.host as module
    with desktop(tmp_path) as owner:
        session = owner.threads.session
        monkeypatch.setattr(module, "CALL_SECONDS", 0.2)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(session.start, "Too late", request_id="request-one", generation=session.events.generation)
            sleep(0.6)  # The application thread is busy the whole time.
            assert future.done() and future.exception().code == "unavailable"
        QTest.qWait(100)
        assert len(owner.threads.views) == 1 and client(session.snapshot)["threads"] == []
