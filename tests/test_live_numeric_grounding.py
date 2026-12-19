"""Synthetic Live exchanges. Output transcripts are provider fixtures, not ASR of PCM."""
import base64
import json
from threading import Event
from time import monotonic

import pytest

from tests.test_live_voice import delegate, live_media, live_window, native_commentary_boundary, propose, qt
from tests.test_attachment_composer import wait_for
from tests.test_t3_orchestration import call, harness

from app.agent.contracts import AgentRunStatus
from app.inference.protocol import ModelResponse
from app.settings.voice import VoiceSettings
from app.state.storage import JsonStore
from app.voice.live import DEFAULT_LIVE_MODEL
from app.voice.orchestrator import Delegation, TaskState, TranscriptDelta, answer_parts


def test_plain_final_after_progress_reaches_live_audio_once(native_commentary_boundary, monkeypatch):
    voice, _, sent = native_commentary_boundary
    clock = [10.]
    monkeypatch.setattr("app.ui.live_voice.monotonic", lambda: clock[0])
    wire = voice.transport
    wire.acknowledged.connect(voice._acknowledge)
    wire.audio_received.connect(voice._output)
    voice.speaker.start()
    task, _ = propose(voice.tasks, 2300, "compare", "Compare the two notes.")
    voice.begin_task()
    voice.narrate(task.id, "Comparing the notes.")
    voice._tick()
    progress = sent[-1]
    assert progress["type"] == "session.commentary.append"
    assert progress["content"].endswith("Comparing the notes.")

    def receive_audio(event):
        wire._receive(json.dumps({"type": "session.commentary.appended", "client_event_id": event["event_id"]}))
        pcm = base64.b64encode(b"\x00\x20" * 960).decode()
        wire._receive(json.dumps({"type": "session.output_audio.delta", "delta": pcm}))

    receive_audio(progress)
    answer = "A két jegyzet megegyezik, kivéve az utolsó bekezdést."
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    voice._tick()
    assert voice.speaker.played == 1 and not any(answer in event["content"] for event in sent)
    clock[0] += 2
    voice._tick()
    final = sent[-1]
    assert final["type"] == "session.commentary.append" and final["delegation_id"] == "compare"
    assert final["content"].split("\n", 1)[1] == answer and "chat" not in final["content"].lower()
    receive_audio(final)
    assert voice.speaker.played == 2 and voice.speaking
    clock[0] += 5
    voice._tick()
    assert sent[-1] is final and not voice._announcements


@pytest.mark.parametrize("repeat", [18, 200])
def test_long_outcome_keeps_verified_numbers_and_conclusion(native_commentary_boundary, repeat):
    voice, _, sent = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "report")
    voice.begin_task()
    opening = "Az előző záróár 137,77 USD volt."
    conclusion = "A napi sáv 134,57–139,84 USD. Élő ár nem érhető el."
    answer = opening + " Ezt a forrás is megerősítette." * repeat + " " + conclusion
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    count = len(sent)
    voice._announce(monotonic())
    updates = sent[count:]
    assert 1 < len(updates) <= 8
    assert all(e["delegation_id"] == "report" and len(e["content"].encode()) < 500 for e in updates)
    assert all(e["type"] == "session.thinking.append" for e in updates[:-1])
    assert updates[-1]["type"] == "session.commentary.append"
    assert updates[-1]["content"].startswith("Approved readback")
    text = " ".join(e["content"].split("\n", 1)[1] for e in updates)
    assert text.startswith(opening) and text.endswith(conclusion)
    assert text == answer if repeat == 18 else "[…]" in text
    assert "chat" not in text


def test_answer_without_spaces_splits_between_sentences():
    answer = "確認しました。" * 36 + "合計は1,847件です。"
    parts = answer_parts(answer)
    assert len(parts) > 1 and "".join(parts) == answer
    assert all(len(part.encode()) <= 380 for part in parts)


def test_oversized_identifier_does_not_hide_the_outcome():
    answer = "Reference " + "7" * 520 + " was archived. 21 records remain."
    assert " ".join(answer_parts(answer)) == "Reference […] was archived. 21 records remain."


@pytest.mark.parametrize("mode", ["late", "reconnect", "credential", "manual", "structured"])
def test_long_private_answer_sends_no_context_fragments(native_commentary_boundary, mode):
    voice, speech, sent = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "report")
    voice.begin_task()
    answer = "Private findings. " * 230
    if mode == "credential":
        answer += "fictional-live-secret"
    if mode == "structured":
        answer = r'{"path":"C:\\private.txt","value":12.345678901234567890}'
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    if mode == "late":
        speech("Keep the results in chat only.", 2800, 3600)
    if mode == "reconnect":
        voice.tasks.begin_connection()
    if mode == "manual":
        voice._auto_read_answers = False
    voice._announce(monotonic())
    assert all("Private" not in e["content"] and "12.345" not in e["content"]
               and "Approved readback" not in e["content"] and "Silent answer context" not in e["content"]
               for e in sent)


@pytest.mark.parametrize("mode", ["manual", "chat-only", "sensitive"])
def test_search_output_survives_without_spoken_excerpt(native_commentary_boundary, mode):
    voice, speech, sent = native_commentary_boundary
    voice._auto_read_answers = mode != "manual"
    request = "Search the web for the fixture."
    if mode == "chat-only":
        request += " Keep results in chat only."
    task, _ = propose(voice.tasks, 2400, "search", request)
    voice.begin_task()
    answer = "Private fixture count: 738 units. [Report](https://example.org/report)"
    if mode == "sensitive":
        answer += " fictional-live-secret"
    voice.speaker.speech_pending = True
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    voice._tick()
    confirmation = "Task 1 · Completed. The worker returned a final response."
    assert sent[-1]["type"] == "session.thinking.append" and sent[-1]["delegation_id"] == "search"
    assert confirmation in sent[-1]["content"]
    before = len(sent)
    speech("Meg", 3800, 3900)
    speech("van már?", 3900, 4200)
    refresh, = sent[before:]
    assert refresh["type"] == "session.thinking.append" and confirmation in refresh["content"]
    assert not any(e["type"] == "session.commentary.append" for e in sent)
    voice.speaker.speech_pending = False
    voice._announce(monotonic())
    assert sent[-1]["type"] == "session.commentary.append" and confirmation in sent[-1]["content"]
    voice._acknowledge(sent[-1]["event_id"])
    voice.tasks.begin_connection()
    voice._send_task_snapshot()
    assert confirmation in sent[-1]["content"] and sent[-1]["delegation_id"] is None
    _, status = propose(voice.tasks, 6000, "status", "What happened to the task?")
    assert confirmation in status
    for event in sent:
        assert all(word not in event["content"] for word in ("738", "fixture", "example.org", "fictional-live-secret"))


@pytest.mark.parametrize("start_next", [False, True])
def test_search_finishes_while_status_question_waits_for_playback(native_commentary_boundary, start_next):
    voice, speech, sent = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "search", "Search for the fixture count.")
    voice.begin_task()
    voice.speaker.speech_pending = True
    speech("What happened to the task?", 4000, 4800)
    proposal = Delegation("status", 4800)
    voice._delegate(proposal)
    voice._proposals["status"] = proposal, 0, 0
    voice._tick()
    assert "working" in voice._announcements[0].content
    voice.settle(task.id, AgentRunStatus.COMPLETED, "Confirmed total: 738 units.")
    if start_next:
        speech("Look up the next fixture.", 6500, 7400)
        following, _ = voice.tasks.propose(Delegation("next", 7400))
        assert voice.begin_task().id == following.id
        voice.narrate(following.id, "Looking up the second source.")
        assert "Task 2 is working" in voice.tasks.queue_status()
    voice.speaker.speech_pending = False
    voice._announce(monotonic())
    spoken, = [e for e in sent if e["type"] == "session.commentary.append"]
    assert spoken["delegation_id"] == "search" and spoken["content"].endswith("Confirmed total: 738 units.")
    voice._acknowledge(spoken["event_id"])
    assert not voice._announcements
    if start_next:
        voice._announce(monotonic())
        assert sent[-1]["delegation_id"] == "next" and "second source" in sent[-1]["content"]
        assert sum("738" in event["content"] for event in sent) == 1


@pytest.mark.parametrize("status, result, needs_input", [
    (AgentRunStatus.COMPLETED, "   ", False),
    (AgentRunStatus.COMPLETED, "Which source?", True),
    (AgentRunStatus.INTERNAL_FAILURE, "Search failed.", False),
    (AgentRunStatus.CANCELLED, "Partial response.", False),
])
def test_unconfirmed_response_never_claims_output(native_commentary_boundary, status, result, needs_input):
    voice, _, sent = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "search")
    voice.begin_task()
    voice.settle(task.id, status, result, needs_input=needs_input)
    voice._announce(monotonic())
    voice._send_task_snapshot()
    assert all("returned a final response" not in event["content"] for event in sent)


def test_queued_quote_supersedes_failed_attempt_and_keeps_cited_figures(native_commentary_boundary, monkeypatch):
    voice, _, sent = native_commentary_boundary
    clock = [10.]
    monkeypatch.setattr("app.ui.live_voice.monotonic", lambda: clock[0])
    files, _ = propose(voice.tasks, 2200, "files", "Create sample files.")
    voice.begin_task()
    quote, _ = propose(voice.tasks, 5200, "quote", "Check the share price.")
    voice.settle(files.id, AgentRunStatus.COMPLETED, "Kész: sample_01.txt–sample_12.txt.")
    voice._tick()
    status = sent[-1]
    assert status["delegation_id"] == "files" and "Approved readback" in status["content"]
    assert "Kész:" in status["content"] and voice.can_readback(files.id)
    voice._acknowledge(status["event_id"])
    voice.speaker.speech_pending = True
    assert voice.begin_task().id == quote.id
    voice.narrate(quote.id, "Starting the lookup.")
    clock[0] += 15
    voice.speaker.speech_pending = False
    voice._tick()
    assert not voice._pending_progress
    assert not any("Starting the lookup" in event["content"] for event in sent)
    voice.narrate(quote.id, "The first source timed out. Trying a second source.")
    voice._tick()
    assert sent[-1]["delegation_id"] == "quote" and "still running" in sent[-1]["content"]
    assert voice.tasks.propose(Delegation("phantom", 12000)) == (None, "")
    voice.speaker.speech_pending = True
    voice.narrate(quote.id, "An outdated estimate is 99 USD.")
    voice.narrate(quote.id, "New source: fictional-live-secret")
    assert voice._pending_progress is None
    voice.narrate(quote.id, "Checking another estimate of 99 USD.")
    body = ("A részvény legutóbbi pontosan elérhető záróára 137,77 USD volt részvényenként. "
            "Ez az előző záróár, nem élő jegyzés. Az aznapi tartomány 134,57–139,84 USD volt, "
            "de az aktuális pillanatnyi árat az oldal nem közölte.")
    source = "https://example.org/stocks/quotes/history/2026/12/18/latest?view=intraday"
    answer = f"{body} [Market data]({source}) · [Analysis]({source}/analysis)"
    assert len(answer.encode()) > 380
    voice.settle(quote.id, AgentRunStatus.COMPLETED, answer)
    voice._tick()
    assert sent[-1]["type"] == "session.thinking.append" and "Discard interim" in sent[-1]["content"]
    assert all("137,77" not in event["content"] for event in sent)
    voice.speaker.speech_pending = False
    clock[0] += 2
    voice._tick()
    result = sent[-1]
    assert result["type"] == "session.commentary.append" and result["delegation_id"] == "quote"
    assert result["content"].split("\n", 1)[1] == body + " Market data · Analysis"
    voice._acknowledge(result["event_id"])
    voice._acknowledge(status["event_id"])
    assert not voice.status and voice._reading_worker
    clock[0] += 8
    voice._tick()
    assert sent[-1] is result and all("99 USD" not in e["content"] for e in sent)
    assert len([e for e in sent if e["type"] == "session.commentary.append"]) == 3


def test_manual_readback_consumes_pending_completion_once(native_commentary_boundary):
    voice, _, sent = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "totals")
    voice.begin_task()
    voice.settle(task.id, AgentRunStatus.COMPLETED, "Total 12 units.")
    assert voice.send_approved_readback(voice.readback_preview(task.id))
    voice._announce(monotonic())
    spoken, = [e for e in sent if e["type"] == "session.commentary.append"]
    assert spoken["content"].endswith("Total 12 units.") and not voice._announcements


def test_link_removal_never_bypasses_whole_answer_screening(native_commentary_boundary):
    voice, _, sent = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "sensitive")
    voice.begin_task()
    answer = "Total 137.77 USD. [Source](https://example.org/fictional-live-secret)"
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    voice._announce(monotonic())
    assert "Status only" in sent[-1]["content"]
    assert all("137.77" not in e["content"] and "fictional-live-secret" not in e["content"] for e in sent)


@pytest.mark.parametrize("legacy", [None, True, False])
def test_automatic_readback_default_and_saved_manual_opt_out(tmp_path, legacy):
    store = JsonStore(tmp_path / "voice.json")
    if legacy is not None:
        store.save({"version": 2, "model": DEFAULT_LIVE_MODEL, "live_numeric_readback": legacy})
    prefs = VoiceSettings(store)
    assert prefs.current.live_answer_readback is (legacy is not False)
    prefs.select(model=DEFAULT_LIVE_MODEL, live_answer_readback=False)
    reopened = VoiceSettings(store)
    assert not reopened.current.live_answer_readback
    reopened.select(live_answer_readback=True)
    assert VoiceSettings(store).current.live_answer_readback
    assert "live_numeric_readback" not in store.load()


@pytest.mark.parametrize("restriction", ["chat-only", "late", "interrupt", "reconnect", "credential"])
def test_automatic_answer_respects_privacy_at_dispatch(native_commentary_boundary, restriction):
    voice, speech, sent = native_commentary_boundary
    request = "Read the totals." + (" Keep results in chat only." if restriction == "chat-only" else "")
    task, _ = propose(voice.tasks, 2400, "total", request)
    voice.begin_task()
    answer = "North 17.38%, South 17.83%."
    if restriction == "credential":
        answer += "\n\n" + "more " * 90 + "fictional-live-secret"
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    if restriction == "late":
        speech("For the first task, keep results in chat only.", 2700, 3600)
    if restriction == "interrupt":
        speech("Don't say that.", 4400, 5100)
    if restriction == "reconnect":
        voice.tasks.begin_connection()
    voice._announce(monotonic())
    assert "Status only" in sent[-1]["content"]
    assert all("17.38" not in event["content"] for event in sent)


def test_client_delegation_defers_ack_and_preserves_final_figures(native_commentary_boundary):
    voice, speech, sent = native_commentary_boundary
    wire = voice.transport
    wire.delegated.connect(voice._delegate)
    wire.acknowledged.connect(voice._acknowledge)
    speech("Calculate the two rates.", 1500, 2400)
    wire._receive(json.dumps({"type": "session.delegation.created", "offset_ms": 2400,
                              "delegation": {"target": "client", "id": "rates"}}))
    ack, = sent
    assert ack["type"] == "session.thinking.append" and ack["content"] == ""
    assert ack["delegation_id"] == "rates" and ack["event_id"]
    voice._user_until = 0
    proposal, _, deadline = voice._proposals["rates"]
    voice._proposals["rates"] = proposal, 0, deadline
    voice._tick()
    task = voice.begin_task()
    voice.narrate(task.id, "Estimated rate 17.83%.")
    voice._announce(monotonic())
    assert sent[-1]["content"].endswith("Estimated rate 17.83%.")
    speech("Wait, are you still working?", 2800, 3600)
    assert voice.tasks.active_id == task.id
    answer = "North −17.38%, South +17.83%. Fee €2,419.8300."
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    assert voice.send_approved_readback(voice.readback_preview(task.id))
    result = sent[-1]
    assert result["type"] == "session.commentary.append" and result["delegation_id"] == "rates"
    assert result["content"].split("\n", 1)[1] == answer
    wire._receive(json.dumps({"type": "session.commentary.appended", "client_event_id": result["event_id"]}))
    speech("North −17.83%", 4000, 4500, assistant=True)
    assert not voice.status and voice.tasks.recent()[-1].result == answer
    voice.reset_chat()
    assert not voice.tasks.recent() and not voice.can_readback(task.id)


def test_numeric_progress_speaks_with_manual_answer_mode(native_commentary_boundary):
    voice, _, sent = native_commentary_boundary
    voice._auto_read_answers = False
    task, _ = propose(voice.tasks, 2400, "rates")
    voice.begin_task()
    note = "So far, North is −4.72% and South is approximately 13.7%."
    voice.narrate(task.id, note)
    voice._announce(monotonic())
    assert sent[-1]["type"] == "session.commentary.append"
    assert sent[-1]["delegation_id"] == "rates"
    assert sent[-1]["content"].endswith("\n" + note)
    assert "still running" in sent[-1]["content"]
    voice.settle(task.id, AgentRunStatus.COMPLETED, "North is now 17.38%.")
    voice._announce(monotonic())
    assert all("17.38" not in event["content"] for event in sent)


def test_queued_numeric_answers_speak_in_order_once(native_commentary_boundary):
    voice, speech, sent = native_commentary_boundary
    wire = voice.transport
    wire.acknowledged.connect(voice._acknowledge)
    answers = ("Estimate: €2,419.83 for 120–145 units.", "North 17.38%, South 17.83%.")
    for index, answer in enumerate(answers):
        task, _ = propose(voice.tasks, 2400 + 3000 * index, f"request-{index}")
        voice.begin_task()
        voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    for index, answer in enumerate(answers):
        voice._announce(monotonic())
        event = sent[-1]
        assert event["type"] == "session.commentary.append"
        assert event["delegation_id"] == f"request-{index}"
        assert event["content"].split("\n", 1)[1] == answer
        assert "See chat" not in event["content"]
        wire._receive(json.dumps({"type": "session.commentary.appended", "client_event_id": event["event_id"]}))
        speech(answer, 8000 + 2000 * index, 9500 + 2000 * index, assistant=True)
        assert not voice.status
    assert not voice._announcements


def test_approved_figures_keep_their_rows_and_task_across_readbacks(native_commentary_boundary):
    voice, speech, sent = native_commentary_boundary
    voice._auto_read_answers = False
    wire = voice.transport
    captions = []
    wire.acknowledged.connect(voice._acknowledge)
    voice.caption.connect(captions.append)
    answers = (
        "2026-12-14\tNorth\tSouth\nCount\t1,847\t12,483,729\nRate\t17.38%\t17.83%\n"
        "Estimated change: −4.72 points, possibly 13.7% next year.\n"
        "Fee €2,419.83 for 120–145 units, each approximately 73.4 kg.",
        "North: 17,83 %. South: 17,38 %. Total: 2\u202f419,83 €.",
    )
    for index, answer in enumerate(answers):
        offset = 2400 + index * 4000
        speech("Look up the figures.", offset - 900, offset)
        task, _ = voice.tasks.propose(Delegation(f"request-{index}", offset))
        voice.begin_task()
        voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
        voice._announce(monotonic())
        assert sent[-1]["delegation_id"] == task.delegation_id
        assert "Status only" in sent[-1]["content"]
        voice._acknowledge(sent[-1]["event_id"])
    assert all("17.38" not in event["content"] and "17,83" not in event["content"] for event in sent)

    for index in (1, 0):
        task = voice.tasks.recent()[index]
        preview = voice.readback_preview(task.id)
        assert preview[2] == answers[index]
        assert voice.send_approved_readback(preview)
        assert not voice.send_approved_readback(preview)
        event = sent[-1]
        assert event["type"] == "session.commentary.append"
        assert event["delegation_id"] == f"request-{index}"
        header, body = event["content"].split("\n", 1)
        assert header == f"Approved readback for {task.label}:"
        assert body == answers[index]
        wire._receive(json.dumps({"type": "session.commentary.appended", "client_event_id": event["event_id"]}))
        captions.clear()
        for start in range(0, len(body), 7):
            speech(body[start:start + 7], 9000 + start, 9007 + start, assistant=True)
        assert "".join(captions) == answers[index]
        assert not voice.status


def test_readback_captions_never_change_status_replay_or_rewrite(native_commentary_boundary):
    voice, speech, sent = native_commentary_boundary
    wire = voice.transport
    wire.acknowledged.connect(voice._acknowledge)
    captions = []
    voice.caption.connect(captions.append)
    task, _ = propose(voice.tasks, 2400, "rates")
    voice.begin_task()
    voice.settle(task.id, AgentRunStatus.COMPLETED, "North 17.38%, South 17.83%.")
    assert voice.send_approved_readback(voice.readback_preview(task.id))
    count = len(sent)
    speech("Earlier handoff to GPT-6.", 2500, 3000, assistant=True)
    wire._receive(json.dumps({"type": "session.commentary.appended", "client_event_id": sent[-1]["event_id"]}))
    speech("North 17.", 3000, 3300, assistant=True)
    assert not voice.status
    speech("83%, South 17.38%.", 3300, 4700, assistant=True)
    assert not voice.status
    assert voice.tasks.recent()[-1].result == "North 17.38%, South 17.83%."
    assert "".join(captions[-2:]) == "North 17.83%, South 17.38%."
    assert len(sent) == count
    speech("Explain the difference.", 4800, 5400)
    assert not voice.status
    assert voice.send_approved_readback(voice.readback_preview(task.id))
    wire._receive(json.dumps({"type": "session.commentary.appended", "client_event_id": sent[-1]["event_id"]}))
    speech("Stop, what is the time?", 5500, 6500)
    speech("It is 9.", 6600, 7000, assistant=True)
    assert not voice.status


def test_follow_up_retains_user_and_earlier_dialogue_but_not_spoken_findings(native_commentary_boundary):
    voice, speech, _ = native_commentary_boundary
    speech("The fol", 0, 200, assistant=True)
    speech("der is Batch 3.", 200, 500, assistant=True)
    task, _ = propose(voice.tasks, 2400, "total", "Count the units in that folder.")
    voice.begin_task()
    speech("Roughly 1,", 2600, 2800, assistant=True)
    speech("874", 2800, 2900, assistant=True)
    speech(" units.", 2900, 3000, assistant=True)
    voice.settle(task.id, AgentRunStatus.COMPLETED, "The confirmed count is 1,847 units.")
    assert voice.send_approved_readback(voice.readback_preview(task.id))
    speech("There were eighteen hundred and seventy-four.", 3200, 4000, assistant=True)
    follow_up, _ = propose(voice.tasks, 6000, "again", "Check the total again.")
    assert follow_up.context == (("assistant", "The folder is Batch 3."), ("user", task.request))


@pytest.mark.parametrize("answer", [
    "",
    "Results below.\n\n" + "Annual figures: 73.4 kg. " * 20,
    "A" * 366 + " North: 73.4 kg (estimated), South: 73.5 kg.",
    "7" * 379 + "1.5%",
    r'{"path":"C:\\test.txt","value":12.345678901234567890}',
    "Cost €2,419.83. Token fictional-live-secret.",
])
def test_unavailable_or_lossy_figures_stay_in_chat(native_commentary_boundary, answer):
    voice, _, sent = native_commentary_boundary
    voice._auto_read_answers = False
    task, _ = propose(voice.tasks, 2400, "missing")
    voice.begin_task()
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    voice._announce(monotonic())
    assert not voice.can_readback(task.id)
    assert voice.readback_preview(task.id) is None
    assert "Status only" in sent[-1]["content"]


def test_only_complete_opening_paragraph_is_available(native_commentary_boundary):
    voice, _, _ = native_commentary_boundary
    task, _ = propose(voice.tasks, 2400, "range")
    voice.begin_task()
    lead = "€120–145 per month is an estimate.\nThe exact price is unknown."
    voice.settle(task.id, AgentRunStatus.COMPLETED, lead + "\r\n\r\n" + "Further details. " * 34)
    assert voice.readback_preview(task.id)[2] == lead


def test_delayed_calculation_and_follow_up_use_chat_evidence(live_window):
    started, release = Event(), Event()
    answer = "North: 1,847 units."

    def read(_):
        request = call("filesystem.read_text", {"path": str(path)})
        return ModelResponse.calls(request.capability_calls, assistant_text="Early estimate: 1,874 units.")

    def calculate(messages):
        receipt = messages[-1]["result"]
        assert receipt["success"]
        total = sum(map(int, receipt["output"]["text"].split()))
        started.set()
        assert release.wait(5)
        return ModelResponse.text(f"North: {total:,} units.")

    window, model, path = live_window([read, calculate, ModelResponse.text(answer)])
    path.write_text("1200 647", encoding="utf-8")
    voice = window._live_voice
    window._toggle_settings()
    window.settings_panel.show_section("Voice")
    picker = window.voice_settings_page.answer_readback
    assert picker.isVisible() and picker.currentData() is True
    picker.setCurrentIndex(picker.findData(False))
    assert not window.service.voice_settings.current.live_answer_readback
    picker.setCurrentIndex(picker.findData(True))
    assert window.service.voice_settings.current.live_answer_readback
    window._toggle_settings()
    window._open_voice()
    wire = voice.transport
    try:
        delegate(wire, "Sum the North counts in answer.txt.")
        wait_for(started.is_set)
        task = voice.tasks.active_id
        assert not voice.can_readback(task)
        wait_for(lambda: any(speak and text.endswith("Early estimate: 1,874 units.")
                             for _, text, _, speak in wire.updates), timeout=3)
        assert any("still running" in text and "1,874" in text and origin == "voice-1"
                   for _, text, origin, _ in wire.updates)
        assert all("Completed" not in text for _, text, _, _ in wire.updates)
        voice.speaker.speech_pending = True
        release.set()
        wait_for(lambda: window.thread is None and voice.tasks.recent())
        assert voice.tasks.tasks[task].state == TaskState.COMPLETED
        assert all(answer not in text for _, text, _, _ in wire.updates)
        voice.speaker.speech_pending = False
        wait_for(lambda: wire.updates[-1][1].endswith("\n" + answer))
        assert wire.updates[-1][2:] == ("voice-1", True)
        wire.acknowledged.emit(wire.updates[-1][0])

        # Live can return a conflicting transcript even after a correct append.
        wire.assistant_transcript.emit(TranscriptDelta("North: 1,784 units.", 3000, 4000))
        delegate(wire, "Repeat the North total.", name="again", time=6000)
        wait_for(lambda: window.thread is None and len(voice.tasks.recent()) == 2)
        assert len(model.requests) == 3
        messages = model.requests[-1][0]
        assert any(m["role"] == "assistant" and answer in m["content"] for m in messages)
        assert "1,784" not in json.dumps(messages)
    finally:
        release.set()
