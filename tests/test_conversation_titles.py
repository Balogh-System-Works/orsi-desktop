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
    ("Investigate why the application startup animation stutters", "Fix startup stutter"),
    ("Help me understand how Git branches work", "Explain Git branches"),
    ("Segíts megérteni, hogyan működik a mesterséges intelligencia", "Magyarázd el az MI-t"),
    ("Írj egy verset az elmúlásról", "Írj verset az elmúlásról"),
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
        assert observed == ["Explain Git branches"] and len(model.calls) == 1
        assert service.list_sessions()[0]["title"] == "Explain Git branches"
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
    '{"title":"a","title":"b"}', json.dumps({"title": "ő" * 257}), "x" * 2000, TimeoutError(),
])
def test_failed_projection_keeps_a_readable_local_title(tmp_path, invalid):
    model = Titles(invalid)
    model.release.set()
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run("Írj egy verset az elmúlásról")
        service.titles.drain()
        assert service.list_sessions()[0]["title"] == "Írj verset az elmúlásról"
        assert len(model.requests) == 1
    finally:
        service.shutdown()


def test_context_at_end_survives_long_preamble(tmp_path):
    from app.conversation.titles import navigation_title
    text = "Could you please help me? " + "Some background. " * 120 + "I need help with payroll reconciliation."
    model = Titles('{"title":"Reconcile payroll"}')
    model.release.set()
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run(text)
        service.titles.drain()
        sent = model.requests[0][-1]["content"]
        assert len(sent.encode()) <= 2400
        assert sent.endswith("payroll reconciliation.")
        assert service.store.thread_summary()["title"] == "Reconcile payroll"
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
        assert len(requests) == 2 and "tools" not in next(body for body in requests if "text" in body)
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
        text = '{"title":"Delivery route planning"}' if "Name a conversation" in body["messages"][0]["content"] else "A reply"
        return {"content": text}, {"choices": [{"finish_reason": "stop"}]}
    monkeypatch.setattr(cloud, "_request_message", request)
    service = desktop(HybridInferenceEngine(local=None, cloud=cloud), tmp_path / "chat.json")
    try:
        service.run("It is time to figure out how to plan the delivery routes.")
        service.titles.drain()
        title = next(body for body in bodies if "Name a conversation" in body["messages"][0]["content"])
        assert len(bodies) == 2 and 128 < title["max_tokens"] <= 1024 and "tools" not in title
        assert service.store.thread_summary()["title"] == "Delivery route planning"
        cloud.set_api_key("another-synthetic-key")
        assert not service.suggest_thread_title() and len(bodies) == 2
    finally:
        service.shutdown()


def test_lazy_local_projection_before_reply_has_no_tools_or_history(tmp_path):
    from app.inference.engine import InferenceEngine
    from app.inference.hybrid import HybridInferenceEngine, LazyInferenceEngine
    from app.inference.summary_request import summary_token_limit

    calls = []
    class Local(InferenceEngine):
        def respond(self, messages):
            calls.append((summary_token_limit(), messages))
            return '{"title":"Thread title generation"}' if summary_token_limit() else "A private answer"

    engine = HybridInferenceEngine(local=LazyInferenceEngine(Local, context_length=8192), cloud=None)
    service = desktop(engine, tmp_path / "chat.json")
    prompt = "I have a problem. The app copies my first words instead of naming a conversation."
    try:
        assert service.run(prompt) == "A private answer"
        assert service.store.thread_summary()["title"] == "Thread title generation"
        assert [limit for limit, _ in calls] == [64, None] and summary_token_limit() is None
        assert [m["role"] for m in calls[0][1]] == ["system", "user"]
        assert calls[0][1][-1]["content"] == prompt
        assert "A private answer" not in str(calls[0])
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


@pytest.mark.parametrize("prompt", [
    "Fix login redirect", "Fix login redirect after logout", "Please fix login redirect after logout",
])
def test_action_title_can_match_the_first_words(tmp_path, prompt):
    model = Titles('{"title":"Fix login redirect"}')
    model.release.set()
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run(prompt)
        service.titles.drain()
        assert service.store.thread_summary()["title"] == "Fix login redirect"
        policy = model.requests[0][0]["content"]
        assert "imperative verb" in policy and "24 characters" in policy
    finally:
        service.shutdown()


def test_overlong_title_is_capped_before_saving_and_reopening(tmp_path):
    model = Titles('{"title":"Fix login redirect behavior"}')
    model.release.set()
    path = tmp_path / "chat.json"
    service = desktop(model, path)
    try:
        service.run("Users are redirected incorrectly after signing out.")
        service.titles.drain()
        assert service.store.thread_summary()["title"] == "Fix login redirect"
    finally:
        service.shutdown()
    assert ConversationStore(path).thread_summary()["title"] == "Fix login redirect"


def test_same_model_shortens_a_long_name(tmp_path):
    model = Titles(None)
    model.release.set()
    answers = ['{"title":"Merge the inventory spreadsheets into a report"}', '{"title":"Merge stock reports"}']
    respond = model.project_title
    def project_title(messages, *, cancellation):
        model.value = answers[len(model.requests)]
        return respond(messages, cancellation=cancellation)
    model.project_title = project_title
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run("Write a script that merges our inventory spreadsheets.")
        service.titles.drain()
        assert service.store.thread_summary()["title"] == "Merge stock reports"
        assert [m["content"] for m in model.requests[1][1:]] == ["Merge the inventory spreadsheets into a report"]
        assert len(model.requests) == 2
    finally:
        service.shutdown()


@pytest.mark.parametrize("second", [TimeoutError(), "not JSON", '{"title":"Merge the inventory spreadsheets again"}'])
def test_failed_shortening_keeps_whole_words(tmp_path, second):
    model = Titles(None)
    model.release.set()
    respond = model.project_title
    def project_title(messages, *, cancellation):
        model.value = second if model.requests else '{"title":"Merge the inventory spreadsheets"}'
        return respond(messages, cancellation=cancellation)
    model.project_title = project_title
    service = desktop(model, tmp_path / "chat.json")
    try:
        service.run("Write a script for our stock files.")
        service.titles.drain()
        assert service.store.thread_summary()["title"] == "Merge the inventory"
        assert len(model.requests) == 2
    finally:
        service.shutdown()


def test_task_in_the_middle_of_a_prompt_reaches_the_model(tmp_path):
    model = Titles('{"title":"Merge spreadsheets"}')
    model.release.set()
    service = desktop(model, tmp_path / "chat.json")
    text = "Some context about the shop. " * 15 + "Merge the three spreadsheets. " + "Dates vary by file. " * 20
    try:
        service.run(text)
        service.titles.drain()
        assert "Merge the three spreadsheets." in model.requests[0][-1]["content"]
    finally:
        service.shutdown()


@pytest.mark.parametrize("answer, title", [
    ('```json\n{"title":"Merge spreadsheets"}\n```', "Merge spreadsheets"),
    ('Here is the title: {"title":"Merge spreadsheets"}', "Merge spreadsheets"),
    ('{"title":"Plan A/B test"}', "Plan A/B test"), ('{"title":"Fix CI/CD pipeline"}', "Fix CI/CD pipeline"),
    ('{"title":"Fix src/app/main.py"}', ""), ('{"title":"Open /etc/ssh"}', ""), ('{"title":"Read ~/a/b"}', ""),
    ('{"title":"Open C:\\\\a"}', ""), ('{"title":"One"} {"title":"Two"}', ""),
])
def test_wrapped_answers_and_short_pairs_are_names_but_paths_are_not(answer, title):
    assert _parse(answer) == title


def test_title_limit_preserves_legacy_records(tmp_path):
    from app.conversation.titles import navigation_title
    path = tmp_path / "chat.json"
    store = ConversationStore(path)
    assert store.rename_session(store.session_id, "a" * 24)
    with pytest.raises(ValueError):
        store.rename_session(store.session_id, "b" * 25)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["title"] = "x" * 28
    path.write_text(json.dumps(document), encoding="utf-8")
    reopened = ConversationStore(path)
    assert navigation_title(reopened.thread_summary()) == "x" * 23 + "…"
    assert reopened.thread_summary()["title"] == "x" * 28


def test_title_screening_precedes_clipping():
    from app.conversation.titles import _excerpt
    assert _parse(json.dumps({"title": "Fix issue in the login flow password=synthetic-fixture"})) == ""
    assert _parse(json.dumps({"title": "Review " + "x" * 30}), sensitive=lambda t: "x" * 30 in t) == ""
    assert _parse('{"title":"Could you please help me"}') == ""
    assert _parse('{"title":"Fix ABC-123 login!"}') == "Fix ABC-123 login"
    assert _fallback("Debug C:/private/report.py startup") == "Debug startup"
    assert _fallback('Debug "C:/private/secret project file" startup') == "Debug startup"
    excerpt = _excerpt("🚀" * 1200 + "修复登录")
    assert len(excerpt.encode()) <= 2400 and excerpt.endswith("修复登录")


def test_markdown_subjects_keep_words_without_links_or_code_blocks():
    from app.conversation.titles import navigation_title
    assert _fallback("Explain `merge` conflicts") == "Explain merge conflicts"
    assert _fallback("/goal Review [expenses](https://example.test/expenses)") == "Review expenses"
    assert _fallback("Debug `C:\\private\\report.py` startup") == "Debug startup"
    assert _fallback("Fix the parser ```python\nprivate_value = 10") == "Fix the parser"
    assert navigation_title({"title": "Explain `merge` conflicts"}) == "Explain merge conflicts"
    assert navigation_title({"title": "My own name", "named": True}) == "My own name"


def test_unicode_length_and_formatting():
    assert _parse(json.dumps({"title": "“🚂 " + "o\u030b" * 28 + "!”"})) == "ő" * 24
    assert _parse(json.dumps({"title": "会" * 27 + " 名"})) == "会" * 24
    assert _parse('{"title":"Title: Budapest by Rail..."}') == "Budapest by Rail"
    assert _fallback("Segíts megérteni, hogyan működik a mesterséges intelligencia") == "Segíts megérteni, hogya…"


WAREHOUSE_REQUEST = (
    "Create a workspace on my Desktop named ORSI-Benchmark-B. Build a complete local warehouse simulation "
    "application using Python and a browser-based frontend. Implement inventory management, inbound and "
    "outbound shipments, simulated order generation, warehouse capacity tracking and a real-time statistics "
    "dashboard. Generate synthetic data, implement at least 25 automated tests, execute the tests, fix failures "
    "and verify the frontend visually. Produce technical documentation and a final validation report. Work "
    "through each implementation stage independently and report progress throughout. Use localhost only. "
    "Keep all generated files inside ORSI-Benchmark-B. Do not access existing personal files or repositories."
)


def test_title_prioritizes_deliverable_over_setup_and_prohibitions():
    assert _fallback(WAREHOUSE_REQUEST) == "Build warehouse simulat…"
    assert _fallback("Build a weather app") == "Build a weather app"
    assert _fallback("Create a budget tracker") == "Create a budget tracker"
    assert _fallback("Create a folder for my project. Build a local train schedule dashboard using Python. "
                     "Do not touch existing data.") == "Build train schedule da…"


def test_cloud_title_during_blocked_first_reply(tmp_path, make_engine):
    from concurrent.futures import ThreadPoolExecutor
    started, release, saved = Event(), Event(), Event()
    requests = []

    async def handle(wire):
        body = json.loads(wire.content)
        requests.append(body)
        if "text" in body:
            while not started.is_set() and not release.is_set():
                await asyncio.sleep(.01)
            payload = response('{"title":"existing personal files"}', id="resp_name")
        else:
            started.set()
            while not release.is_set():
                await asyncio.sleep(.01)
            payload = response("Finished", id="resp_reply")
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    service = desktop(make_engine(handle), tmp_path / "chat.json")
    service.titles.changed = saved.set
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            reply = pool.submit(service.run, WAREHOUSE_REQUEST)
            assert started.wait(5) and saved.wait(5)
            assert not reply.done() and service.store.pending_turn()
            assert service.store.thread_summary()["title"] == "Build warehouse simulat…"
            assert service.store.visible_messages()[0].content == WAREHOUSE_REQUEST
            assert len(requests) == 2
            title_request = next(body for body in requests if "text" in body)
            prompt = title_request["input"][-1]["content"]
            assert "warehouse simulation" in prompt and "existing personal files" not in prompt
            release.set()
            assert reply.result(timeout=5) == "Finished"
            assert service.store.thread_summary()["title"] == "Build warehouse simulat…"
        finally:
            release.set()
            service.shutdown()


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


def test_recipient_change_stops_inflight_title_without_resending(tmp_path, make_engine):
    entered, stopped = Event(), Event()
    requests = []

    async def handle(wire):
        body = json.loads(wire.content)
        requests.append(body)
        if "text" in body:
            entered.set()
            try:
                await asyncio.sleep(30)
            finally:
                stopped.set()
        return httpx.Response(200, content=encode(events(response("Synthetic reply"))),
                              headers={"content-type": "text/event-stream"})

    engine = make_engine(handle)
    service = desktop(engine, tmp_path / "chat.json")
    try:
        assert service.run("Build a budget tracker") == "Synthetic reply"
        assert entered.wait(3)
        engine.set_api_key("another-synthetic-key")
        assert stopped.wait(3)
        service.titles.drain()
        assert len(requests) == 2 and not engine._title_runners
        assert service.store.thread_summary()["title"] == "Build a budget tracker"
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
        title = next(body for body in requests if "text" in body)
        assert title["text"]["format"]["name"] == "conversation_title"
        assert title["text"]["format"]["schema"]["properties"]["title"] == {
            "type": "string", "minLength": 1}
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
