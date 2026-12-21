"""Synthetic first-message titles, including real SDK request shaping over MockTransport."""
import asyncio
import json
from threading import Event

import httpx
import pytest
from PySide6.QtCore import Qt

from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore, TurnHistoryError
from app.conversation.titles import _fallback, _parse
from app.ui.main_window import MainWindow
from tests.test_application_shutdown import wait_for_close
from tests.test_attachment_composer import wait_for
from tests.test_conversation import RecordingInference
from tests.test_openai_phase1 import response
from tests.test_openai_streaming import encode, events, make_engine
from tests.test_progress_narrative import app


class Titles(RecordingInference):
    mode = "cloud"

    def __init__(self, value):
        super().__init__("Synthetic reply")
        self.value = value
        self.started, self.release = Event(), Event()
        self.requests = []

    def processing_recipient(self):
        return "cloud:" + "1" * 64, 1

    def project_title(self, messages, *, cancellation):
        self.requests.append(messages)
        self.started.set()
        if not self.release.wait(5):
            raise TimeoutError
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def desktop(model, path):
    return ConversationService(model, ConversationStore(path), automatic_titles=True)


@pytest.mark.parametrize("text,title", [
    ("Investigate why the application startup animation stutters", "Startup Animation Fix"),
    ("Help me understand how Git branches work", "Understanding Git Branches"),
    ("Segíts megérteni, hogyan működik a mesterséges intelligencia", "A mesterséges intelligencia"),
    ("Írj egy verset az elmúlásról", "Vers az elmúlásról"),
])
def test_title_uses_only_saved_first_message_and_survives_restart(tmp_path, text, title):
    model = Titles(json.dumps({"title": title}))
    service = desktop(model, tmp_path / "chat.json")
    saved = Event()
    service.titles.changed = saved.set
    try:
        assert service.run(text) == "Synthetic reply"
        assert model.started.wait(2)
        assert json.loads(service.store.path.read_text(encoding="utf-8"))["messages"][0]["content"] == text
        assert [m["role"] for m in model.requests[0]] == ["system", "user"]
        assert model.requests[0][-1]["content"] == text
        model.release.set()
        assert saved.wait(3)
        service.run("Another question")
        assert len(model.requests) == 1
        assert service.list_sessions()[0]["title"] == title
        assert title not in str(model.calls[-1])
    finally:
        model.release.set()
        service.shutdown()
    restarted = ConversationStore(service.store.path)
    assert restarted.list_sessions()[0]["title"] == title
    assert len(restarted.visible_messages()) == 4


@pytest.mark.parametrize("protected", [False, True])
def test_late_title_follows_archived_session_across_workspaces(tmp_path, protected):
    path = tmp_path / "chat.json"
    if protected:
        from app.vault.engine import Vault
        from app.vault.session import ProfileSession
        session = ProfileSession(Vault.create(tmp_path / "profile", b"synthetic-title-password"))
        path = session.storage_path("state/conversation_v1/conversation.json")
    model = Titles('{"title":"Git branches"}')
    service = desktop(model, path)
    saved = Event()
    service.titles.changed = saved.set
    try:
        first = service.store.session_id
        service.run("Explain how Git branches work")
        assert model.started.wait(2)
        workspace = tmp_path / "other"
        workspace.mkdir()
        service.new_session(preserve_history=True, directory=workspace)
        second = service.store.session_id
        before = service.list_sessions()
        model.release.set()
        assert saved.wait(3)
        assert service.store.session_id == second
        assert service.store.working_directory == str(workspace)
        assert service.list_sessions() == [before[0], dict(before[1], title="Git branches")]
        service.restore_session(first)
        assert service.list_sessions()[0]["title"] == "Git branches"
        assert len(service.store.visible_messages()) == 2
    finally:
        model.release.set()
        service.shutdown()
        if protected:
            session.lock()


@pytest.mark.parametrize("archive", [False, True])
def test_manual_rename_wins_in_flight(tmp_path, archive):
    model = Titles('{"title":"Late result"}')
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run("Explain the difference")
        assert model.started.wait(2)
        first = service.store.session_id
        if archive:
            service.new_session(preserve_history=True)
        assert service.store.rename_session(first, "My own name")
        model.release.set()
        service.titles.drain()
        assert next(row for row in service.list_sessions() if row["session_id"] == first)["title"] == "My own name"
    finally:
        model.release.set()
        service.shutdown()


def test_failed_persistence_never_submits_title(tmp_path, monkeypatch):
    model = Titles(None)
    service = desktop(model, tmp_path / "chat.json")
    def fail(*args, **kwargs):
        raise OSError("Synthetic failure")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(service.store, "_save_document", fail)
            with pytest.raises(TurnHistoryError):
                service.run("Explain branches")
        assert not model.requests and not service.store.messages()
    finally:
        service.shutdown()


def test_local_title_starts_after_admission_without_reentering_model(tmp_path):
    saved = Event()
    model = RecordingInference()
    service = desktop(model, tmp_path / "chat.json")
    service.titles.changed = saved.set
    observed = []
    try:
        def admitted():
            if saved.wait(3):
                observed.append(service.list_sessions()[0]["title"])
        service.run("Help me understand how Git branches work", admission_observer=admitted)
        assert observed == ["Understanding Git branches"] and len(model.calls) == 1
        assert service.list_sessions()[0]["title"] == "Understanding Git branches"
    finally:
        service.shutdown()


def test_existing_name_and_deleted_chat_do_not_receive_late_titles(tmp_path):
    model = Titles('{"title":"Unexpected"}')
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.store.rename_session(service.store.session_id, "Manual")
        service.run("Explain profiles")
        assert service.list_sessions()[0]["title"] == "Manual" and not model.requests
        service.new_session()
        service.run("Explain workspaces")
        assert model.started.wait(2)
        service.new_session()
        model.release.set()
        service.titles.drain()
        assert len(model.requests) == 1
        assert [row["title"] for row in service.list_sessions()] == ["New conversation"]
    finally:
        model.release.set()
        service.shutdown()


def test_failed_title_write_cannot_replace_the_saved_reply(tmp_path, monkeypatch):
    model = Titles('{"title":"Git branches"}')
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run("Explain Git branching")
        assert model.started.wait(2)
        original = service.store.path.read_bytes()
        def fail(*args):
            raise OSError("Synthetic failure")
        with monkeypatch.context() as patch:
            patch.setattr(service.store, "_save_document", fail)
            model.release.set()
            service.titles.drain()
        assert service.store.path.read_bytes() == original
        assert service.list_sessions()[0]["title"] == "Explain Git branching"
    finally:
        model.release.set()
        service.shutdown()


@pytest.mark.parametrize("invalid", [
    "", None, "{}", '{"title":"New chat"}', '{"title":"Line\\nbreak"}',
    '{"title":"a","title":"b"}', json.dumps({"title": "ő" * 29}), "x" * 2000, TimeoutError(),
])
def test_failed_projection_keeps_a_readable_local_title(tmp_path, invalid):
    model = Titles(invalid)
    model.release.set()
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run("Írj egy verset az elmúlásról")
        service.titles.drain()
        assert service.list_sessions()[0]["title"] == "Vers az elmúlásról"
        assert len(model.requests) == 1
    finally:
        service.shutdown()


def test_context_at_end_survives_long_preamble_and_echo_is_rejected(tmp_path):
    from app.conversation.titles import navigation_title
    text = "Could you please help me? " + "Some background. " * 120 + "I need help with payroll reconciliation."
    model = Titles('{"title":"Could you please help me"}')
    model.release.set()
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run(text)
        service.titles.drain()
        sent = model.requests[0][-1]["content"]
        assert len(sent) <= 1200 and sent.endswith("payroll reconciliation.")
        assert service.store.thread_summary()["title"] == "Payroll reconciliation"
        assert not navigation_title({"title": text[:90]}).startswith("Could you")
    finally:
        service.shutdown()


def test_reasoning_model_has_room_for_contextual_name(tmp_path, make_engine):
    requests = []
    def handle(wire):
        body = json.loads(wire.content)
        requests.append(body)
        generated = "text" in body and body["max_output_tokens"] >= 512
        payload = response('{"title":"Invoice reconciliation"}' if generated else "Synthetic reply",
                           model="gpt-6.1-sol", id=f"resp_{len(requests)}")
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    service = desktop(make_engine(handle, default_model="gpt-6.1-sol"), tmp_path / "chat.json")
    try:
        service.run("I have a problem. The invoices do not match the ledger.")
        service.titles.drain()
        assert service.store.thread_summary()["title"] == "Invoice reconciliation"
        assert len(requests) == 2 and "tools" not in requests[-1]
    finally:
        service.shutdown()


def test_compatible_cloud_projects_once_and_respects_recipient(tmp_path, monkeypatch):
    from app.inference.cloud_backend import OpenAICompatibleInferenceEngine
    from app.inference.hybrid import HybridInferenceEngine
    from tests.test_cloud_inference import cloud_config

    cloud = OpenAICompatibleInferenceEngine(cloud_config(), api_key="synthetic-key")
    bodies = []
    def request(body, **options):
        bodies.append(body)
        text = "A reply" if len(bodies) == 1 else '{"title":"Delivery route planning"}'
        return {"content": text}, {"choices": [{"finish_reason": "stop"}]}
    monkeypatch.setattr(cloud, "_request_message", request)
    service = desktop(HybridInferenceEngine(local=None, cloud=cloud), tmp_path / "chat.json")
    try:
        service.run("It is time to figure out how to plan the delivery routes.")
        service.titles.drain()
        assert len(bodies) == 2 and bodies[-1]["max_tokens"] <= 128 and "tools" not in bodies[-1]
        assert service.store.thread_summary()["title"] == "Delivery route planning"
        cloud.set_api_key("another-synthetic-key")
        assert not service.suggest_thread_title() and len(bodies) == 2
    finally:
        service.shutdown()


def test_lazy_local_projection_after_reply_has_no_tools_or_history(tmp_path):
    from app.inference.engine import InferenceEngine
    from app.inference.hybrid import HybridInferenceEngine, LazyInferenceEngine
    from app.inference.summary_request import summary_token_limit

    calls = []
    class Local(InferenceEngine):
        def respond(self, messages):
            calls.append((summary_token_limit(), messages))
            return "A private answer" if len(calls) == 1 else '{"title":"Thread title generation"}'

    engine = HybridInferenceEngine(local=LazyInferenceEngine(Local, context_length=8192), cloud=None)
    service = desktop(engine, tmp_path / "chat.json")
    prompt = "I have a problem. The app copies my first words instead of naming a conversation."
    try:
        assert service.run(prompt) == "A private answer"
        assert service.store.thread_summary()["title"] == "Thread title generation"
        assert [limit for limit, _ in calls] == [None, 64] and summary_token_limit() is None
        assert [m["role"] for m in calls[-1][1]] == ["system", "user"]
        assert calls[-1][1][-1]["content"] == prompt
        assert "A private answer" not in str(calls[-1])
        assert len(service.store.turns()) == 1
    finally:
        service.shutdown()


def test_suggestion_checks_credentials_before_shortening_the_request(tmp_path):
    model = Titles('{"title":"Unexpected"}')
    service = desktop(model, tmp_path / "chat.json")
    try:
        text = "A" * 800 + " password=synthetic-fixture " + "B" * 800
        assert not service.titles.suggest(text)
        assert not model.requests
    finally:
        model.release.set()
        service.shutdown()


def test_markdown_subjects_keep_words_without_links_or_code_blocks():
    from app.conversation.titles import navigation_title
    assert _fallback("Explain `merge` conflicts") == "Merge conflicts"
    assert _fallback("/goal Review [expenses](https://example.test/expenses)") == "Review expenses"
    assert _fallback("Debug `C:\\private\\report.py` startup") == "Debug startup"
    assert _fallback("Fix the parser ```python\nprivate_value = 10") == "Fix the parser"
    assert navigation_title({"title": "Explain `merge` conflicts"}) == "Merge conflicts"
    assert navigation_title({"title": "My own name", "named": True}) == "My own name"


def test_unicode_length_and_formatting():
    assert _parse(json.dumps({"title": "“🚂 " + "o\u030b" * 28 + "!”"})) == "ő" * 28
    assert _parse(json.dumps({"title": "会" * 27 + " 名"})) == ""
    assert _parse('{"title":"Title: Budapest by Rail..."}') == "Budapest by Rail"
    assert _fallback("Segíts megérteni, hogyan működik a mesterséges intelligencia") == "A mesterséges intelligencia"


def test_sdk_title_is_accounted_without_streaming_into_chat(tmp_path, make_engine):
    def handle(wire):
        body = json.loads(wire.content)
        title = "text" in body
        payload = response('{"title":"Git basics"}' if title else "Synthetic reply",
                           id="resp_title" if title else "resp_chat")
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    service = desktop(make_engine(handle), tmp_path / "chat.json")
    previews = []
    try:
        service.run("Explain Git branching", text_observer=previews.append)
        service.titles.drain()
        document = json.loads(service.store.path.read_text(encoding="utf-8"))
        assert document["title"] == "Git basics"
        assert document["auxiliary_completions"][-1]["usage"]["total_tokens"] == 22
        assert "Git basics" not in str(previews) and "Synthetic reply" in str(previews)
    finally:
        service.shutdown()


def test_next_reply_preempts_slow_tool_free_title_projection(tmp_path, make_engine):
    entered = Event()
    requests = []
    async def handle(wire):
        body = json.loads(wire.content)
        requests.append(body)
        if "text" in body:
            entered.set()
            await asyncio.sleep(30)
        payload = response("Synthetic reply", id=f"resp_{len(requests)}")
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    service = desktop(make_engine(handle), tmp_path / "chat.json")
    try:
        assert service.run("Explain Git branches") == "Synthetic reply"
        assert entered.wait(3)
        title = requests[1]
        assert title["text"]["format"]["name"] == "conversation_title"
        assert title["max_output_tokens"] <= 128 and "tools" not in title and not title["store"]
        assert service.run("Show a branch example") == "Synthetic reply"
        assert len(requests) == 3
    finally:
        service.shutdown()


@pytest.mark.parametrize("hidden", [False, True])
def test_sidebar_refreshes_after_background_result(app, tmp_path, hidden):
    model = Titles('{"title":"Git basics"}')
    service = desktop(model, tmp_path / "chat.json")
    window = MainWindow(service, "history")
    window.show()
    try:
        service.run("Explain Git branching")
        assert model.started.wait(2)
        window.history_button.click()
        wait_for(lambda: window._history_list_thread is None)
        sidebar = window.history_sidebar
        assert sidebar.list.count() == 1
        if hidden:
            window.history_button.click()
        model.release.set()
        if hidden:
            wait_for(lambda: not window._history_loaded)
            assert window._history_list_thread is None
            window.history_button.click()
        wait_for(lambda: sidebar.list.item(0).data(Qt.ItemDataRole.UserRole + 1) == "Git basics")
        assert sidebar.list.item(0).toolTip() == "<qt>Git basics</qt>"
    finally:
        model.release.set()
        window.close()
        wait_for_close(window, app)
