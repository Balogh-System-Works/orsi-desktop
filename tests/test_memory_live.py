"""Opt-in check of meaning search with real provider vectors. Synthetic statements only."""
import os

import pytest

from app.inference.openai_backend import OpenAIResponsesInferenceEngine
from app.memory.index import LEAD, MemoryIndex, Query
from app.memory.vectors import pack
from app.settings.cloud import load_cloud_config

pytestmark = pytest.mark.skipif(os.environ.get("ORSI_RUN_MEMORY_LIVE") != "1",
    reason="Optional live memory check; requires explicit API credential authorization")

FACTS = ["My dog is called Mr. Bean.", "I'm vegetarian.", "I live in Budapest with my sister.",
         "We chose PostgreSQL for the invoice project.", "A nyomtató a második emeleten van.",
         "My flight to Lisbon leaves on 14 March.", "I hate long meetings before noon."]
ASKED = [("Do I have a pet?", 0), ("Van háziállatom?", 0), ("Suggest something for dinner tonight", 1),
         ("Which city am I from?", 2), ("What storage does the billing system use?", 3),
         ("Where can I print this?", 4), ("When is my trip to Portugal?", 5),
         ("Pick a time for the team call tomorrow", 6)]
UNRELATED = ["Write a haiku about autumn rain.", "Explain binary search in Python.", "ok, do it",
             "Translate 'good morning' to French."]


def test_related_facts_are_found_and_unrelated_requests_get_nothing():
    engine = OpenAIResponsesInferenceEngine(load_cloud_config())
    try:
        assert engine.has_api_key
        questions = [question for question, _ in ASKED] + UNRELATED
        vectors = engine.embed_texts([*FACTS, *questions], scope=engine.processing_recipient()[0])
    finally:
        engine.close()
    facts, asked = vectors[:len(FACTS)], vectors[len(FACTS):]
    index = MemoryIndex()
    index.replace("chat", scope="live", folder=None, messages=[("2026-12-01", fact) for fact in FACTS])
    index.learn("live", {fact: pack(vector) for fact, vector in zip(FACTS, facts)})
    missed = []
    for position, (question, vector) in enumerate(zip(questions, asked)):
        scores = [sum(a * b for a, b in zip(vector, fact)) for fact in facts]
        found = [note.text for note in index.search(Query(question, vector), scope="live", folder=None)][:4]
        expected = FACTS[ASKED[position][1]] if position < len(ASKED) else None
        best = scores[ASKED[position][1]] if expected else max(scores)
        good = expected in found if expected else not found
        print(f"{'ok  ' if good else 'MISS'} {best:.2f} (cutoff {LEAD}) {question}")
        if not good:
            missed.append(question)
    assert not missed
