"""Preview rendering and final reply handoff in the Qt conversation view."""
import json

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from tests.test_openai_phase1 import response
from tests.test_openai_streaming import make_engine, events, encode
from tests.test_openai_tools import function
from tests.test_attachment_composer import windows


def test_empty_stream_reset_keeps_current_answer_until_replacement(windows):
    window = windows()
    window._set_busy(True)
    window._stream_preview("The proposed answer.")
    window.chat.set_activity("Checking completion…")
    window._stream_preview("")  # A fresh work/tool stream after a continue assessment.
    assert window.chat.stream_preview.text() == "The proposed answer."
    assert window.chat.stream_preview.isVisible()
    assert window.chat.activity_label.text() == "Checking completion…"
    window._stream_preview("The updated answer.")
    assert window.chat.stream_preview.text() == "The updated answer."
    window._set_busy(False)
    assert window.chat.stream_preview.text() == ""
    window._set_busy(True)
    assert window.chat.stream_preview.text() == ""


@pytest.mark.parametrize("error", [False, True])
def test_final_handoff_keeps_answer_visible_during_context_refresh(windows, monkeypatch, error):
    window = windows()
    window._set_busy(True)
    window._stream_preview("The completed answer.")
    during_refresh = []
    def refresh():
        during_refresh.append((window.chat.stream_preview.text(), window.chat.stream_preview.isVisible()))
    monkeypatch.setattr(window, "_update_context_window", refresh)
    monkeypatch.setattr(window.notifications, "notify", lambda *_: None)
    add_message = window.chat.add_message
    def install_final(*args, **kwargs):
        assert window.chat.stream_preview.isVisible()
        return add_message(*args, **kwargs)
    monkeypatch.setattr(window.chat, "add_message", install_final)
    window._done("The completed answer.", error)
    assert during_refresh == [("The completed answer.", True)]
    assert len(window.chat._messages) == 1
    assert window.chat.stream_preview.text() == ""
    assert not window._preview_active


def test_late_progress_note_does_not_hide_streamed_answer(windows):
    from app.runtime.semantic_progress import NarrativeItem

    window = windows()
    window._set_busy(True)
    window._stream_preview("The answer is ready.")
    window.chat.append_narrative(NarrativeItem("prior-note", "I reviewed the inputs."))
    assert window.chat.stream_preview.isVisible()
    assert window.chat.stream_preview.text() == "The answer is ready."


def test_successful_reply_keeps_stage_and_cloud_timings_in_technical_details(windows, monkeypatch):
    from app.inference.completion import CompletionMetadata, CompletionText
    from app.inference.openai_metrics import OpenAIRequestMetrics

    window = windows()
    window._set_busy(True)
    monkeypatch.setattr(window.chat, "response_duration", lambda: 10.25)
    window.chat.record_activity("Saving the conversation…")
    completion = CompletionMetadata(request_metrics=OpenAIRequestMetrics(
        outcome="completed", attempts=1, queue_ms=120, first_text_ms=6500, duration_ms=7800,
        request_phase="reply"))
    window._done(CompletionText("Good evening.", completion), False)
    details = window.chat.technical_details.toPlainText()
    assert "[+10.25s] Saving the conversation…" in details
    assert "local queue 0.12s · first text 6.50s · request duration 7.80s" in details
    assert details.index("Reply worker finished.") < details.index("Final reply ready.")
    assert "Good evening." not in details


@pytest.mark.parametrize("mode", ["local", "cloud"])
def test_clarification_handoff_unlocks_composer_and_retains_interview(tmp_path, monkeypatch, mode):
    from PySide6.QtWidgets import QApplication
    from app.agent.contracts import AgentRunStatus
    from app.inference.protocol import ModelResponse
    from app.ui.main_window import MainWindow
    from tests.test_attachment_composer import wait_for
    from tests.test_bounded_edit_recovery import RoomyScriptedModel
    from tests.test_skill_activation import make_service, skill_payload

    app = QApplication.instance() or QApplication([])
    request = "Refine a prompt for a portfolio website."
    questions = ("Answer these questions and I will write one complete prompt in a code block.\n"
        "1. What work should it showcase?\n2. Who is the audience?\n3. What style should it use?")
    answers = "Photography, prospective clients, and a minimal monochrome style."
    final = "```text\nCreate a minimal monochrome photography portfolio for prospective clients.\n```"
    model = RoomyScriptedModel([ModelResponse.text(questions), ModelResponse.text(final)])
    model.mode = mode
    service, _ = make_service(tmp_path, model=model, agent=True,
        body="Ask three clarification questions first. After the user answers, write one complete fenced prompt.")
    window = MainWindow(service, "fixture")
    monkeypatch.setattr(window.notifications, "notify", lambda *_: None)
    window.show()
    try:
        window.skill_picker.select_name("style")
        window.input.setPlainText(request)
        window.submit()
        # Text typed now is added to this task. No second message can start.
        assert window.input.isEnabled() and window.stop.isVisible() and not window.send.isVisible()
        wait_for(lambda: window.thread is None)
        assert window.input.isEnabled() and window.send.isEnabled()
        assert service.store.visible_messages()[-1].content == questions
        assert service._turn_result.status == AgentRunStatus.COMPLETED
        assert not service._turn_result.completion.incomplete
        skill_messages = [message for message in model.requests[0]
                          if message["role"] == "system" and "\nACTIVE SKILL\n" in message["content"]]
        assert skill_payload(skill_messages)["name"] == "style"

        window.input.setPlainText(answers)
        window.submit()
        wait_for(lambda: window.thread is None)
        assert window.input.isEnabled() and window.send.isEnabled()
        assert service.store.visible_messages()[-1].content == final
        assert [m for m in model.requests[1] if m["role"] in {"user", "assistant"}] == [
            {"role": "user", "content": request},
            {"role": "assistant", "content": questions},
            {"role": "user", "content": answers}]
        assert len(model.requests) == 2 and len(window.chat._messages) == 4
        assert all(turn.outcome.status == AgentRunStatus.COMPLETED for turn in service.store.turns())
    finally:
        window.close()
        service.shutdown()
        app.processEvents()


def test_agent_commit_keeps_provider_replay_and_next_turn(make_engine, tmp_path):
    import httpx

    requests = []
    first_answer = "The project contains the inspected folder."
    next_answer = "The follow-up answer."

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        index = len(requests)
        if index == 1:
            definition = runtime.registry.model_definitions()[0]
            payload = response(id="resp_stat", output=[function(definition, {"path": str(tmp_path)}, call_id="call_stat")])
        else:
            assert index in (2, 3)
            if index == 2:
                assert any(item.get("call_id") == "call_stat" and item["type"] == "function_call_output"
                           for item in body["input"])
            else:
                prior_answers = [part["text"] for item in body["input"] if item.get("role") == "assistant"
                                 for part in item.get("content", ()) if part.get("type") == "output_text"]
                assert prior_answers == [first_answer]
            payload = response(first_answer if index == 2 else next_answer, id=f"resp_{index}")
            payload["output"][0]["id"] = f"msg_{index}"
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    engine = make_engine(handle)
    policy = HostAccessPolicy.full_local(application_root=tmp_path, user_home=tmp_path, acknowledged=True)
    runtime = build_agent_runtime(engine, config=AgentFeatureConfig(filesystem_stat_enabled=True, full_local_read_enabled=True),
        portable_root=tmp_path, state_directory=tmp_path / "state", host_access_policy=policy)
    service = ConversationService(engine, ConversationStore(tmp_path / "chat.json"), agent_runtime=runtime,
        portable_root=tmp_path, allowed_read_roots=(tmp_path,), host_access_policy=policy)
    previews = []
    try:
        assert service.run("Summarize the project", text_observer=previews.append) == first_answer
        assert service.run("Follow up on the project", text_observer=previews.append) == next_answer
        assert not previews
        assert len(requests) == 3
        restored = ConversationStore(service.store.path)
        assert [item.content for item in restored.visible_messages() if item.role == "assistant"] == [first_answer, next_answer]
        assert len(restored.turns()[0].provider_responses) == 2
        assert len(restored.turns()[1].provider_responses) == 1
    finally:
        service.shutdown()


def test_luna_medium_desktop_analysis_without_inline_selection(tmp_path, monkeypatch, make_engine):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from app.inference.hybrid import HybridInferenceEngine
    from app.ui.main_window import MainWindow
    from tests.test_attachment_composer import wait_for
    import asyncio
    import httpx
    from threading import Event
    from app.ui.chat import _split_fenced_code

    app = QApplication.instance() or QApplication([])
    request = ("Our distribution centre shipped 10,000 orders in May and 12,000 in June. "
               "Labour rose from 1000 to 1500 hours. Defects rose from 1% to 3%. "
               "Analyse the figures and tell me what concerns you.")
    answer = ("Volume grew 20%, but labour grew 50%. Orders per hour fell from 10 to 8. "
              "The bigger concern is the **increase in defects** from 1% to 3%. "
              "These figures do not establish the cause.")
    expected = "How can I isolate the cause of the rising defect rate?"
    selection = json.dumps({"suggestion": expected})
    release = Event()
    bodies = []

    async def handle(wire):
        bodies.append(json.loads(wire.content))
        index = len(bodies)
        if index == 1:
            # Multipart assistant output used to join the metadata opener
            # directly to the answer, leaving an unmatched closing fence.
            payload = response(answer[:70])
            payload["output"].append(dict(response(answer[70:])["output"][0], id="msg_part2"))
        elif index == 2:
            while not release.is_set():
                await asyncio.sleep(.01)
            payload = response(selection, id="resp_selection")
        elif index == 3:
            payload = response("The sensor was replaced. Quality has recovered.", id="resp_end")
        else:
            payload = response('{"suggestion":null}', id="resp_none")
        return httpx.Response(200, content=encode(events(payload)), headers={"content-type": "text/event-stream"})

    cloud = make_engine(handle)
    cloud.select_reasoning_effort("medium")
    engine = HybridInferenceEngine(local=None, cloud=cloud, default_mode="cloud", fallback_to_local=False)
    policy = HostAccessPolicy.full_local(application_root=tmp_path, user_home=tmp_path, acknowledged=True)
    runtime = build_agent_runtime(engine, config=AgentFeatureConfig(filesystem_stat_enabled=True,
        full_local_read_enabled=True), portable_root=tmp_path, state_directory=tmp_path / "state",
        host_access_policy=policy)
    service = ConversationService(engine, ConversationStore(tmp_path / "chat.json"), agent_runtime=runtime,
        portable_root=tmp_path, allowed_read_roots=(tmp_path,), host_access_policy=policy)
    async def offline_models(*args):
        return ()
    monkeypatch.setattr("app.inference.model_discovery.fetch_openai_models", offline_models)
    window = MainWindow(service, "SYNTHETIC", inference=engine)
    monkeypatch.setattr(window.notifications, "notify", lambda *_: None)
    window.show()
    try:
        original = window.input.placeholderText()
        window.input.setPlainText(request)
        window.submit()
        wait_for(lambda: window.thread is None, timeout=20)
        assert [m.content for m in service.store.visible_messages()] == [request, answer]
        assert _split_fenced_code(answer + '```orsi_followup\nnull\n```')[-1][0] == "incomplete_code"
        assert _split_fenced_code(answer) == [("text", "", answer)]
        wait_for(lambda: len(bodies) >= 2)
        assert window.input.isEnabled() and window.input.placeholderText() == original
        assert len(window.chat._messages) == 2
        release.set()
        wait_for(lambda: window.input._pending_follow_up is None)
        assert len(bodies) == 2
        primary, helper = bodies
        assert primary["model"] == helper["model"] == "gpt-6-luna"
        assert primary["reasoning"]["effort"] == "medium" and "tools" in primary
        assert "orsi_followup" not in str(primary["input"]) and "text" not in primary
        assert helper["max_output_tokens"] <= 512 and "tools" not in helper
        assert helper["reasoning"]["effort"] == "none" and not helper["store"]
        assert helper["text"]["format"]["strict"] is True
        data = json.loads(helper["input"][-1]["content"])
        assert data["request"] == request and data["answer"] == answer
        assert len(json.loads(service.store.path.read_text())["auxiliary_completions"]) == 1
        assert engine.cloud.last_request_metrics.reasoning_effort == "medium"
        prompt = window.input.placeholderText()
        assert prompt == expected
        assert "Follow-up suggestion ready." in window.chat.technical_details.toPlainText()
        QTest.keyClick(window.input, Qt.Key.Key_Tab)
        assert window.input.toPlainText() == prompt
        QTest.keyClick(window.input, Qt.Key.Key_Return)
        wait_for(lambda: window.thread is None, timeout=20)
        wait_for(lambda: len(bodies) == 4 and window.input._pending_follow_up is None)
        assert bodies[2]["reasoning"]["effort"] == "medium"
        assert selection not in str(bodies[2]["input"])
        assert window.input.placeholderText() == original
        assert "The model chose no follow-up." in window.chat.technical_details.toPlainText()
        assert service.store.messages()[-2]["content"] == prompt
        assert "orsi_followup" not in service.store.messages()[-1]["content"]
    finally:
        release.set()
        window.close()
        service.shutdown()
        app.processEvents()
