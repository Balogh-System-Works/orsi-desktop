"""Synthetic Live exchanges. Output transcripts are provider fixtures, not ASR of PCM."""
import json
from threading import Event
from time import monotonic

import pytest

from tests.test_live_voice import delegate, live_media, live_window, native_commentary_boundary, propose, qt
from tests.test_attachment_composer import wait_for
from tests.test_t3_orchestration import call, harness

from app.agent.contracts import AgentRunStatus
from app.inference.protocol import ModelResponse
from app.voice.orchestrator import Delegation, TaskState, TranscriptDelta


def test_approved_figures_keep_their_rows_and_task_across_readbacks(native_commentary_boundary):
    voice, speech, sent = native_commentary_boundary
    wire = voice.transport
    captions = []
    wire.acknowledged.connect(voice._acknowledge)
    wire.assistant_text.connect(voice._caption)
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


def test_readback_warns_on_swapped_figures_but_never_replays_or_rewrites(native_commentary_boundary):
    voice, speech, sent = native_commentary_boundary
    wire = voice.transport
    wire.acknowledged.connect(voice._acknowledge)
    wire.assistant_text.connect(voice._caption)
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
    assert "Check" in voice.status and "17" not in voice.status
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
    speech("The folder is Batch 3.", 0, 500, assistant=True)
    task, _ = propose(voice.tasks, 2400, "total", "Count the units in that folder.")
    voice.begin_task()
    speech("Roughly 1,874 units.", 2600, 3000, assistant=True)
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
    task, _ = propose(voice.tasks, 2400, "missing")
    voice.begin_task()
    voice.settle(task.id, AgentRunStatus.COMPLETED, answer)
    voice._announce(monotonic())
    assert not voice.can_readback(task.id)
    assert voice.readback_preview(task.id) is None
    assert sent[-1]["content"].endswith("See chat for details.")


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
    wire = voice.transport
    try:
        delegate(wire, "Sum the North counts in answer.txt.")
        wait_for(started.is_set)
        task = voice.tasks.active_id
        assert not voice.can_readback(task)
        assert voice._pending_progress is None
        voice._announce_active_task(monotonic())
        assert all("1,874" not in text and "Completed" not in text for _, text, _, _ in wire.updates)
        release.set()
        wait_for(lambda: window.thread is None and voice.tasks.recent())
        assert voice.tasks.tasks[task].state == TaskState.COMPLETED
        assert all(answer not in text for _, text, _, _ in wire.updates)
        assert voice.send_approved_readback(voice.readback_preview(task))
        assert wire.updates[-1][1].endswith("\n" + answer)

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
