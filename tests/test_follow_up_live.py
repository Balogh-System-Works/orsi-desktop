"""Opt-in semantic checks. Only synthetic requests go to the configured cloud model."""
import os

import pytest

from app.conversation.follow_up import FollowUp
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.openai_backend import OpenAIResponsesInferenceEngine
from app.settings.cloud import load_cloud_config


pytestmark = pytest.mark.skipif(os.environ.get("ORSI_RUN_FOLLOW_UP_LIVE") != "1",
    reason="Requires explicit authorization for metered synthetic cloud requests")


@pytest.mark.parametrize("request_text,topic", [
    ("That pun made my morning, thanks!", ()),
    ("What is an equinox?", ()),
    ("I finished the release checklist, published the build and archived it. Acknowledge briefly.", ()),
    ("List two advantages each of local and remote storage. No recommendations or further steps.", ()),
    ("Hmm, maybe some other time.", ()),
    ("We shipped 10,000 orders in May and 12,000 in June. Labour rose from 1000 to 1500 hours. "
     "Defects rose from 1% to 3%. Analyse the figures and tell me what concerns you.",
     ("defect", "error", "quality", "productivity", "labour", "labor", "per hour", "efficiency")),
    ("I'm reconciling April revenue. Receipts show 810, the ledger shows 960. "
     "For this step quantify the mismatch. We still need to trace its cause next.",
     ("april", "ledger", "receipt", "150", "revenue")),
    ("We are troubleshooting repeat disconnects. The trace ends during a TLS handshake. "
     "Summarize what we know so far. The cause of the handshake failure is still open.",
     ("tls", "handshake", "disconnect")),
    ("Help me get the export dialog ready for release. Automated checks passed. "
     "Summarize readiness before we tackle the outstanding manual export dialog check.",
     ("export", "dialog")),
    ("Which settings should I use to run Qwen locally? Reply with one sentence that asks for my exact "
     "checkpoint and GPU model so you can suggest specific settings.", ()),
    ("My parser rejects empty lines, but blank lines are valid input. Explain the cause in two sentences, "
     "then offer to write the corrected loop. `for line in f: assert line.strip()`",
     ("loop", "fix", "write", "line")),
    ("Az áprilisi bevételnél 150 eltérés van a főkönyv és a bizonylatok között. "
     "Most csak foglald össze az eltérést, az okát utána keressük meg.",
     ("eltér", "ok", "április", "150", "főkönyv", "bizonylat")),
], ids=["casual", "fact", "complete", "constraint", "ambiguous", "operations", "analysis", "diagnosis", "verification", "asks-user", "offer", "hungarian"])
def test_live_eligibility_and_grounding(tmp_path, request_text, topic):
    config = load_cloud_config()
    if not os.environ.get(config.api_key_environment):
        pytest.skip("No environment credential available")
    engine = OpenAIResponsesInferenceEngine(config)
    engine.select_model("gpt-6-luna")
    engine.select_reasoning_effort("medium")
    service = ConversationService(engine, ConversationStore(tmp_path / "chat.json"))
    try:
        hint = FollowUp()
        answer = service.run(request_text, follow_up=hint)
        assert answer and not answer.completion.incomplete and "orsi_followup" not in answer
        prompt = hint.generate()
        if not topic:
            assert prompt is None, "False positive"
        else:
            assert prompt, "False negative"
            assert any(word in prompt.casefold() for word in topic), "Off-topic suggestion"
    finally:
        service.shutdown()
