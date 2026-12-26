"""What the user adds while O.R.S.I. works. Synthetic data through the real runtime and stores."""
from contextlib import contextmanager
from functools import partial
from threading import Event

import pytest
from PySide6.QtCore import QMimeData, Qt
from PySide6.QtGui import QImage

from app.agent.contracts import AgentRunStatus
from app.conversation.guidance import MAX_TEXT, MAX_WAITING, NOTICE, GuidanceInbox, GuidanceRefused
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.protocol import ModelResponse
from app.orchestration.completion_report import requested_checks
from app.orchestration.store import RunStore, RunStateUnavailable
from app.settings.agent import AgentFeatureConfig
from tests.test_auto_compaction import OBJECTIVE, Crash, Script, assert_contexts, call, operations, setup  # noqa: F401
from tests.test_session_host import client, row, refused as client_refused
from tests.test_threads import desktop
from tests.test_web_access import PASSWORD, Browser, port  # noqa: F401
from tests.test_workstation import QTest, until

REQUEST = "Read the notes and write a summary file."
DONE = ModelResponse.text("The summary is ready.")


class Session:
    """One saved conversation with a scripted model. Replies may add guidance while they are written."""
    def __init__(self, setup, replies, *, name="conversation", preserve_pending=False, **options):
        make, self.root, self.project, policy = setup
        self.model = Script(replies)
        self.model.context_length = options.pop("context_length", 40000)
        runtime, _, _ = make(model=self.model, **options)
        self.states = []
        self.store = ConversationStore(self.root / "state" / f"{name}.json", preserve_pending=preserve_pending)
        self.service = ConversationService(self.model, self.store, agent_runtime=runtime, portable_root=self.root,
            allowed_read_roots=(self.project,), host_access_policy=policy)

    def run(self, text=REQUEST):
        return self.service.run(text, guidance_observer=self.observe)

    def observe(self, change):
        item, state = change
        self.states.append((item.text, state))

    def during(self, reply, *texts):
        """A reply during which the user sends these messages."""
        def respond(messages):
            for text in texts:
                self.service.guide(text)
            return reply
        return respond

    def read(self, name="notes.txt", identity="read-1"):
        path = self.project / name
        path.write_text("Synthetic notes.", encoding="utf-8")
        return call("filesystem.read_text", {"path": str(path)}, identity)

    def write(self, text, identity, name="summary.txt"):
        return call("filesystem.write_text", {"path": str(self.project / name), "text": text}, identity)

    def script(self, *replies):
        self.model.responses = iter(replies)


def said(messages):
    return [message["content"] for message in messages if message.get("role") == "user"]


def refused(call, *args):
    try:
        call(*args)
    except GuidanceRefused as error:
        return error.code
    return "accepted"  # Raising here, inside a model reply, would leave the run waiting.


def test_guidance_arrives_between_steps_and_keeps_the_request_and_progress(setup):
    session = Session(setup, ())
    session.script(session.during(session.read(), "Write it in Hungarian.", "Keep it to one line."),
                   session.write("Egy sor.", "write-1"), DONE)
    assert session.run() == "The summary is ready."
    first, second, third = session.model.requests
    assert said(first) == [REQUEST]
    assert said(second) == said(third) == [REQUEST, "Write it in Hungarian.", "Keep it to one line."]
    # After the finished step, with the reason it is there, and never as a new request.
    assert [message["role"] for message in second[-5:]] == ["assistant", "capability", "system", "user", "user"]
    assert second[-3]["content"] == NOTICE and [m for m in third if m.get("content") == NOTICE] == [second[-3]]
    assert session.states == [(text, state) for state in ("waiting", "delivered")
                              for text in ("Write it in Hungarian.", "Keep it to one line.")]
    turn = session.store.turns()[0]
    assert len(session.store.turns()) == 1 and turn.goal.objective == REQUEST and len(turn.settled_calls) == 2


def test_late_guidance_is_reported_and_never_carried_over(setup):
    session = Session(setup, ())
    session.script(session.during(DONE, "Add a title."), DONE)
    assert session.run() == "The summary is ready."
    assert session.states == [("Add a title.", "waiting"), ("Add a title.", "undelivered")]
    assert not session.store.visible_messages()[0].guidance and len(session.model.requests) == 1
    assert refused(session.service.guide, "Too late.") == "stale"
    session.run("Something else.")
    assert "Add a title." not in str(session.model.requests)


@pytest.mark.parametrize("ending", ["stopped", "failed"])
def test_guidance_waiting_when_a_run_stops_or_fails_is_not_delivered(setup, ending):
    session = Session(setup, ())

    def end(messages):
        session.service.guide("Use the other file.")
        if ending == "stopped":
            session.service.cancel_current_task()
            return session.read()
        raise RuntimeError("Synthetic failure.")
    session.script(end)
    if ending == "stopped":
        session.run()
        assert session.service.turn_status == AgentRunStatus.CANCELLED
    else:
        with pytest.raises(Exception):
            session.run()
    assert session.states == [("Use the other file.", "waiting"), ("Use the other file.", "undelivered")]
    assert not session.store.visible_messages()[0].guidance


def test_guidance_is_saved_with_its_request_and_later_turns_see_it_in_place(setup):
    session = Session(setup, ())
    session.script(session.read(), session.during(session.write("One.", "write-1"), "Call it brief.txt."),
                   session.write("One.", "write-2", "brief.txt"), DONE, ModelResponse.text("You asked for brief.txt."))
    session.run()
    saved = session.store.visible_messages()
    assert [(message.role, [item.text for item in message.guidance]) for message in saved] == [
        ("user", ["Call it brief.txt."]), ("assistant", [])]
    assert saved[0].content == REQUEST and saved[0].guidance[0].after_calls == 2
    session.run("Which name did I choose?")
    history = session.model.requests[-1]
    order = [message["role"] if message["role"] != "user" else message["content"] for message in history
             if message["role"] in ("user", "capability")]
    assert order == [REQUEST, "capability", "capability", "Call it brief.txt.", "capability", "Which name did I choose?"]
    # A restart, the summarized history, recall and memory keep it too.
    again = ConversationStore(session.store.path)
    assert said(again.agent_messages()) == said(history)
    assert said(again.agent_messages(summarize_completed=True)) == said(history)
    assert again.recall_turn("turn-1")["request"]["added_while_working"] == ["Call it brief.txt."]
    source = ConversationStore.read_memory_source(again.session_id, again.path)
    assert [text for _, text in source["messages"]] == said(history)


def test_conversations_without_guidance_are_saved_as_before(setup):
    session = Session(setup, (DONE,))
    session.run()
    assert "guidance" not in session.store.path.read_text(encoding="utf-8")


def test_a_reply_without_steps_refuses_guidance_at_once(setup):
    session = Session(setup, ())
    codes = []
    session.model.respond = lambda messages: codes.append(refused(session.service.guide, "Do it now.")) or "Hello."
    assert session.run("hello") == "Hello."
    assert codes == ["stale"] and session.states == []


def test_only_plain_bounded_text_is_accepted(setup):
    session = Session(setup, ())
    session.model.contains_cloud_credential = lambda value, **_: "synthetic-secret" in str(value)
    codes = []

    def respond(messages):
        for text in ("", "   ", None, "x" * (MAX_TEXT + 1), "/skill writer", "Use synthetic-secret to sign in."):
            codes.append(refused(session.service.guide, text))
        for number in range(MAX_WAITING):
            session.service.guide(f"Note {number}.")
        codes.append(refused(session.service.guide, "One more."))
        return session.read()
    session.script(respond, DONE)
    session.run()
    assert codes == ["invalid"] * 6 + ["busy"]
    assert said(session.model.requests[-1]) == [REQUEST, *(f"Note {number}." for number in range(MAX_WAITING))]


def test_guidance_and_the_request_survive_compaction(setup):
    session = Session(setup, (), context_length=10000)
    replies = operations(session.project, 12)
    replies[1] = session.during(replies[1], "Name each receipt in Hungarian.")
    session.script(*replies)
    session.run(OBJECTIVE)
    assert session.service._turn_result.context_compactions >= 1
    assert_contexts(session.model)
    assert all(said(messages).count("Name each receipt in Hungarian.") == 1 for messages in session.model.requests[2:])


def interrupted(setup, monkeypatch, name, crash):
    """End a run without warning after it read guidance, then open its conversation again."""
    session = Session(setup, ())
    session.script(session.during(session.read(), "Write it in Hungarian."), session.write("Egy sor.", "write-1"), DONE)
    original = getattr(RunStore, name)

    def ending(store, *args, **options):
        original(store, *args, **options)
        if crash(store):
            raise Crash()
    with monkeypatch.context() as patch:
        patch.setattr(RunStore, name, ending)
        with pytest.raises(Crash):
            session.run()
    session.service.shutdown()
    return Session(setup, (), preserve_pending=True)


def test_a_restarted_run_continues_with_its_guidance(setup, monkeypatch):
    restarted = interrupted(setup, monkeypatch, "save_continuation",
                            lambda store: "guidance" in store.record.continuation.progress)
    restarted.script(restarted.write("Egy sor.", "write-1"), restarted.during(DONE, "Too late."))
    assert restarted.service.pending_task is not None
    restarted.service.resume_pending_task(guidance_observer=restarted.observe)
    assert [said(messages) for messages in restarted.model.requests] == [[REQUEST, "Write it in Hungarian."]] * 2
    assert restarted.states == [("Write it in Hungarian.", "delivered"), ("Too late.", "waiting"),
                                ("Too late.", "undelivered")]
    assert [item.text for item in restarted.store.visible_messages()[0].guidance] == ["Write it in Hungarian."]


def test_guidance_before_the_first_step_stays_apart_from_the_saved_request(setup, monkeypatch):
    session, checkpoints = Session(setup, ()), []
    session.script(session.read(), DONE)
    run, save = type(session.service.agent_runtime).run, RunStore.save_continuation

    def starting(runtime, *args, **options):
        session.service.guide("Write it in Hungarian.")
        return run(runtime, *args, **options)

    def saving(store, value, **options):
        checkpoints.append(value)
        return save(store, value, **options)
    monkeypatch.setattr(type(session.service.agent_runtime), "run", starting)
    monkeypatch.setattr(RunStore, "save_continuation", saving)
    session.run()
    assert [said(messages) for messages in session.model.requests] == [[REQUEST, "Write it in Hungarian."]] * 2
    assert checkpoints and all(said(value.source_messages) == [REQUEST] for value in checkpoints)


def test_a_run_that_cannot_continue_keeps_its_guidance_in_the_history(setup, monkeypatch):
    restarted = interrupted(setup, monkeypatch, "requested", lambda store: len(store.record.nodes) == 2)
    assert restarted.service.pending_task is None
    restarted.service.settle_unrecoverable_task()
    saved = restarted.store.visible_messages()
    assert [item.text for item in saved[0].guidance] == ["Write it in Hungarian."] and saved[1].stopped


def test_guidance_still_works_when_its_checkpoint_cannot_be_saved(setup, monkeypatch):
    session = Session(setup, ())
    session.script(session.during(session.read(), "Write it in Hungarian."), DONE)
    save, failures = RunStore.save_continuation, []

    def fail(store, value, **options):
        if value.progress.get("guidance"):
            failures.append(True)
            raise RunStateUnavailable("Synthetic full disk.")
        return save(store, value, **options)
    monkeypatch.setattr(RunStore, "save_continuation", fail)
    assert session.run() == "The summary is ready."
    assert failures and session.states[-1] == ("Write it in Hungarian.", "delivered")


@pytest.mark.parametrize("request_text, guidance, expected", [
    ("Fix the bug. Run the tests.", ("Skip the tests, just fix the bug.",), set()),
    ("Fix the bug. Skip the tests.", ("Run the tests.",), {"test"}),
    ("Fix the bug.", ("Run the tests.", "Skip the tests."), set()),
    ("Run the tests. Run the build.", ("Skip the tests.",), {"build"}),
    ("Run the tests.", ("Use shorter names.",), {"test"}),
    ("Run the tests.", ("Skip verification.",), set()),
])
def test_the_newest_word_decides_which_checks_were_asked_for(request_text, guidance, expected):
    assert {check.kind for check in requested_checks(request_text, *guidance)} == expected


@pytest.fixture
def checks(monkeypatch):
    """Offer the tool that runs tests, so a requested check can be asked for once."""
    monkeypatch.setattr("tests.test_auto_compaction.AgentFeatureConfig",
                        partial(AgentFeatureConfig, project_verify_enabled=True))


def test_a_skipped_check_is_not_asked_for_again(setup, checks):
    session = Session(setup, ())
    request = "Write the summary. Run the tests."
    session.script(session.during(session.write("One.", "write-1"), "Skip the tests."), DONE)
    session.run(request)
    assert len(session.model.requests) == 2
    session.script(session.write("Two.", "write-2"), DONE, DONE)
    session.run(request)
    assert len(session.model.requests) == 5  # Without the guidance she is reminded once.


def test_an_earlier_answer_never_stands_in_for_a_reply_to_guidance(setup, checks):
    session = Session(setup, ())

    def lost(messages):
        raise RuntimeError("Synthetic lost connection.")
    session.script(session.write("One.", "write-1"), session.during(DONE, "Add a title."), lost)
    with pytest.raises(Exception):
        session.run("Write the summary. Run the tests.")
    assert session.service.turn_status != AgentRunStatus.COMPLETED
    assert "The summary is ready." in session.store.visible_messages()[-1].content
    session.script(session.write("Two.", "write-2"), DONE, lost)
    session.run("Write the summary. Run the tests.")
    assert session.service.turn_status == AgentRunStatus.COMPLETED


def test_a_displayed_file_does_not_replace_an_answer_that_follows_guidance(setup):
    request = "Show me the contents of the notes file."
    session = Session(setup, ())
    session.script(session.read(), ModelResponse.text("It holds notes."))
    assert "Synthetic notes." in session.run(request)
    session.script(session.during(session.read(identity="read-2"), "Only tell me the topic."),
                   ModelResponse.text("The topic is notes."))
    assert session.run(request) == "The topic is notes."


def test_an_inbox_delivers_each_message_once_and_closes_once():
    seen = []
    inbox = GuidanceInbox(lambda change: seen.append((change[0].text, change[1])))
    first = inbox.add("One")
    taken = inbox.waiting()
    inbox.add("Two")
    inbox.sent(taken)
    inbox.sent(taken)
    assert inbox.delivered == (first,)
    inbox.close()
    inbox.close()
    assert refused(inbox.add, "Three") == "stale"
    assert seen == [("One", "waiting"), ("Two", "waiting"), ("One", "delivered"), ("Two", "undelivered")]


# The window, another client and the phone page work on the same run.

@contextmanager
def working(tmp_path, **options):
    """A desktop thread that waits inside its first model request until it is released."""
    with desktop(tmp_path, tools=True, **options) as owner:
        view, gate = owner.window, Event()
        view._set_tool_approval_required(False)
        model = view.service.agent_runtime.model
        answer, model.asked = model.respond_with_capabilities, []

        def respond(messages, definitions):
            model.asked.append(messages)
            assert gate.wait(30)
            return answer(messages, definitions)
        model.respond_with_capabilities = respond
        view.input.setFocus()
        view.input.setPlainText(f'Write text to "{owner.manager.application_root.parent / "notes-1.txt"}":\nDraft 1')
        view.submit()
        until(lambda: model.asked)
        try:
            yield owner, view, model, gate
        finally:
            gate.set()
            until(lambda: view.thread is None)


def texts(view):
    return [str(band.message._content) for band in view.chat._message_bands if band.from_user]


def notes(view):
    return [band.guidance_note.text() for band in view.chat._message_bands if not band.guidance_note.isHidden()]


def enter(view, text):
    view.input.setPlainText(text)
    QTest.keyClick(view.input, Qt.Key.Key_Return)


def test_the_message_box_adds_to_running_work(tmp_path):
    with working(tmp_path) as (owner, view, model, gate):
        assert view.input.isEnabled() and view.stop.isVisible() and not view.send.isVisible()
        assert view.input.placeholderText() == "Add to what O.R.S.I. is doing"
        view.input.setPlainText("Use a calm tone.")
        assert view.send.isVisible() and view.stop.isVisible() and view.send.isEnabled()
        assert not view.send.geometry().intersects(view.stop.geometry())
        assert view.action_slot.rect().contains(view.send.geometry())
        view.send.click()
        assert view.input.toPlainText() == "" and not view.send.isVisible()
        assert texts(view)[1:] == ["Use a calm tone."] and notes(view) == ["Waiting for the next step"]
        # A command, a file and a skill belong to a new message.
        for refused_text in ("/skill", "/status"):
            enter(view, refused_text)
            assert view.input.toPlainText() == refused_text and not view.attachment_hint.isHidden()
            assert view.skill_picker.popup.isHidden()
        image = QMimeData()
        image.setImageData(QImage(8, 8, QImage.Format.Format_RGB32))
        view.input.insertFromMimeData(image)
        assert not view.attachment_tray.count and "Attach files after" in view.attachment_hint.toolTip()
        view.input.setPlainText("Half a thought")
        gate.set()
        until(lambda: view.thread is None)
        assert said(model.asked[1])[1:] == ["Use a calm tone."] and notes(view) == ["Added while working"]
        assert view.input.toPlainText() == "Half a thought" and view.input.placeholderText() == "Ask O.R.S.I."
        assert view.send.isVisible() and view.send.x() == 0 and view.action_slot.width() == view.send.width()
        # The saved conversation shows it in the same place.
        shown = texts(view)
        view.chat.clear_messages()
        view._render_conversation()
        assert texts(view) == shown and notes(view) == ["Added while working"]
        view.chat.clear_messages()
        view._history_rendered_keys.clear()
        view._render_conversation(prepend=True)
        assert texts(view) == shown


def test_unread_guidance_returns_to_the_message_box_in_order(tmp_path):
    with working(tmp_path) as (owner, view, model, gate):
        enter(view, "First note.")
        enter(view, "Second note.")
        view.input.setPlainText("And a draft")
        view.cancel_current_task()
        assert not view.send.isVisible()
        enter(view, "And a draft")  # Nothing is accepted while it stops.
        gate.set()
        until(lambda: view.thread is None)
        assert view.input.toPlainText() == "First note.\n\nSecond note.\n\nAnd a draft"
        assert len(texts(view)) == 1 and "did not read this" in view.attachment_hint.toolTip()
        assert not view.service.store.visible_messages()[0].guidance


@pytest.mark.parametrize("typing", [True, False])
def test_enter_meant_for_the_message_box_never_approves(tmp_path, typing):
    with working(tmp_path) as (owner, view, model, gate):
        view._set_tool_approval_required(True)
        owner.window.activateWindow()
        view.input.setFocus()
        until(view.input.hasFocus, 5)
        if typing:
            view.input.setPlainText("Wait, use another na")
        else:
            view._typed_at -= 10
        gate.set()
        until(lambda: view._approval_panel is not None)
        panel, target = view._approval_panel, owner.manager.application_root.parent / "notes-1.txt"
        assert not panel.hasFocus() if typing else panel.hasFocus()
        QTest.keyClick(view.focusWidget(), Qt.Key.Key_Return)
        QTest.qWait(150)
        if typing:
            assert not target.exists() and view._approval_panel is panel and "Click here" in panel._hint.text()
            panel.setFocus()
            QTest.qWait(150)
            assert "Click here" not in panel._hint.text()
            QTest.keyClick(panel, Qt.Key.Key_Return)
        until(lambda: view.thread is None)
        assert target.read_bytes() == b"Draft 1\n"


def test_a_client_guides_the_exact_run_once_even_during_a_review(tmp_path):
    with working(tmp_path) as (owner, view, model, gate):
        session, key, run = owner.threads.session, view.service.store.session_id, view.runtime.turn.run_id
        view._set_tool_approval_required(True)
        gate.set()
        until(lambda: view.runtime.pending_approval)
        assert row(session, key)["run"]["takes_guidance"] and row(session, key)["guidance"] == []
        view.input.setPlainText("My own draft")
        added = client(session.guide, key, run, "Keep it short.", request_id="guidance-one")
        assert added == {"thread_id": key, "run_id": run, "guidance_id": "guidance-one", "repeated": False}
        assert client(session.guide, key, run, "Keep it short.", request_id="guidance-one")["repeated"]
        assert client_refused(session.guide, key, run, "Other.", request_id="guidance-one") == "conflict"
        assert client_refused(session.guide, key, "0" * 32, "Other.", request_id="guidance-two") == "stale"
        assert client_refused(session.guide, "missing", run, "Other.", request_id="guidance-two") == "stale"
        assert client_refused(session.guide, key, run, "/skill x", request_id="guidance-two") == "invalid"
        assert client_refused(session.guide, key, run, 5, request_id="guidance-two") == "invalid"
        assert client_refused(session.guide, key, run, "Other.", request_id="short") == "invalid"
        assert row(session, key)["guidance"] == [
            {"guidance_id": "guidance-one", "text": "Keep it short.", "state": "waiting"}]
        assert texts(view)[1:] == ["Keep it short."] and view.runtime.pending_approval  # Not an answer to the review.
        approval = view.runtime.pending_approval.approval_id
        client(session.decide, key, run, approval, True)
        until(lambda: view.runtime.turn is None)
        assert said(model.asked[1])[1:] == ["Keep it short."] and view.input.toPlainText() == "My own draft"
        assert [item["state"] for item in row(session, key)["guidance"]] == ["delivered"]
        saved = client(session.history, key)["messages"]
        assert [[item["text"] for item in message["guidance"]] for message in saved] == [["Keep it short."], []]
        assert client(session.guide, key, run, "Keep it short.", request_id="guidance-one")["repeated"]
        assert client_refused(session.guide, key, run, "Late.", request_id="guidance-two") == "stale"


def test_a_client_that_was_away_learns_what_was_not_read(tmp_path):
    with working(tmp_path) as (owner, view, model, gate):
        session, key, run = owner.threads.session, view.service.store.session_id, view.runtime.turn.run_id
        client(session.guide, key, run, "Too late.", request_id="guidance-one")
        view.cancel_current_task()
        gate.set()
        until(lambda: view.runtime.turn is None)
        assert row(session, key)["guidance"] == [
            {"guidance_id": "guidance-one", "text": "Too late.", "state": "undelivered"}]
        assert view.input.toPlainText() == "" and len(texts(view)) == 1  # It returns to its sender only.
        owner.threads.new_thread()
        until(lambda: owner.window is not view)
        started = client(session.start, "Again", request_id="request-one", generation=session.events.generation,
                         thread_id=key)
        assert started["thread_id"] == key and row(session, key)["guidance"] == []


def test_the_phone_adds_guidance_over_http(tmp_path, port):  # noqa: F811
    with working(tmp_path) as (owner, view, model, gate):
        web = owner.threads.web
        web.access.set_password(PASSWORD)
        web.access.select(True)
        web.apply()
        until(lambda: web.state == "on", 20)
        phone = Browser(port, through=True)
        path = f"/api/threads/{view.service.store.session_id}/guidance"
        body = {"run_id": view.runtime.turn.run_id, "text": "Keep it short.", "request_id": "guidance-one"}
        assert phone.ask("POST", path, body)[0] == 401
        phone.sign_in()
        assert phone.ask("POST", path, {**body, "extra": 1})[0] == 400
        assert phone.ask("POST", path, {**body, "text": ""})[0] == 400
        assert phone.ask("POST", path, body, {"Origin": "https://other.example"})[0] == 403
        assert not view.runtime.guidance
        assert phone.ask("POST", path, body)[0] == 200 and phone.ask("POST", path, body)[1]["repeated"]
        gate.set()
        until(lambda: view.runtime.turn is None)
        assert said(model.asked[1])[1:] == ["Keep it short."]
        assert phone.ask("POST", path, {**body, "request_id": "guidance-two"})[0] == 409
