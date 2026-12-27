"""Facts, preferences and decisions noted from earlier chats, and forgetting them. No provider, no real profile."""
from datetime import datetime, timedelta, timezone
import json
from time import monotonic, sleep

import pytest

from app.memory import facts as notes
from app.memory.recall import ConversationMemory
from app.memory.vectors import record_name
from app.settings.memory import MemorySettings
from app.state.storage import JsonStore
from tests.test_memory import (BEAN, FIRST, NOTES, SECOND, Chats, Echo, Provider, archive, concept, profile,
                               recipients, settle)  # noqa: F401

DOG = "The user has a dog called Mr. Bean."
DATABASE = "We decided to use PostgreSQL for the invoices."
DECISION = "The user decided on PostgreSQL as storage for the invoices."


class Reader(Provider):
    """A provider that notes prepared facts: message text -> [(kind, text, texts it replaces)]."""
    def __init__(self):
        super().__init__()
        self.notes, self.asked, self.tokens, self.broken = {BEAN: [("about", DOG, ())],
            DATABASE: [("decision", DECISION, ())]}, [], 100, None

    def read_facts(self, messages, schema, *, scope, cancellation=None):
        assert scope == self.scope and schema is notes.SCHEMA
        given = json.loads(messages[-1]["content"])
        self.asked.append(given)
        if self.broken is not None:
            if isinstance(self.broken, Exception):
                raise self.broken
            return self.broken, self.tokens
        known = {item["text"]: item["id"] for item in given["known"]}
        return json.dumps({"notes": [
            {"message": message["message"], "kind": kind, "text": text,
             "replaces": [known[item] for item in replaced if item in known]}
            for message in given["messages"] for kind, text, replaced in self.notes.get(message["text"], ())]}), self.tokens

    @property
    def read(self):
        return [message["text"] for given in self.asked for message in given["messages"]]


def compose(state, session=None):
    return Chats(state, session, facts=state / notes.DIRECTORY, forgotten=JsonStore(state / "memory_forgotten_v1.json"),
                 usage=JsonStore(state / "memory_usage_v1.json"), note_after=0)


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    provider = Reader()
    monkeypatch.setattr(Echo, "mode", "cloud", raising=False)
    monkeypatch.setattr(Echo, "cloud", provider, raising=False)
    monkeypatch.setattr(Echo, "contains_cloud_credential",
                        lambda self, text, source=False: provider.key in str(text), raising=False)
    chats = compose(tmp_path / "state")
    chats.provider = provider
    yield chats
    chats.close()


def noted(chats):
    """Wait until every message was read for facts and understood."""
    deadline = monotonic() + 10
    while True:
        settle(chats)
        if chats.memory._reader is None:
            settle(chats)
            return chats.memory.facts()
        assert monotonic() < deadline
        sleep(.01)


def ask(chats, question, **options):
    options.setdefault("scope", FIRST)
    service = chats.chat(question, **options)
    request = service.inference.request
    chats.finish(service)
    return request


def texts(chats):
    return [fact["text"] for fact in chats.memory.facts()]


def test_lasting_facts_are_noted_with_their_chat_and_reach_a_new_one(cloud):
    dog = cloud.told(BEAN, "Write a haiku about rain.", scope=FIRST)
    cloud.told(DATABASE, scope=FIRST)
    facts = noted(cloud)
    assert [(fact["kind"], fact["text"]) for fact in facts] == [("decision", DECISION), ("about", DOG)]
    assert facts[1]["chats"] == [dog] and facts[1]["said"][:10] == datetime.now(timezone.utc).date().isoformat()
    request = ask(cloud, "Do I have a pet?")
    assert DOG in request and "PostgreSQL" not in request
    # The short fact comes first. Its message only takes room that is left.
    assert request.index(DOG) < request.index(BEAN)


def test_each_message_is_read_once_also_after_a_restart(cloud):
    cloud.told(BEAN, scope=FIRST)
    noted(cloud)
    assert cloud.provider.read == [BEAN]
    ask(cloud, "Do I have a pet?")
    noted(cloud)
    assert cloud.provider.read == [BEAN, "Do I have a pet?"]
    again = ConversationMemory(cloud.root, MemorySettings(), facts=cloud.state / notes.DIRECTORY, note_after=0)
    try:
        assert again._refresh(None, 10) and [fact["text"] for fact in again.facts()] == [DOG]
        assert again._index.unnoted(FIRST, messages=9, chars=9999) is None
    finally:
        again.close()


@pytest.mark.parametrize("question", ["What do you know about me?", "Mit tudsz rólam?"])
def test_a_general_question_gets_an_overview(cloud, question):
    cloud.told(BEAN, scope=FIRST)
    cloud.told(DATABASE, scope=FIRST)
    noted(cloud)
    request = ask(cloud, question)
    assert DOG in request and DECISION in request
    assert NOTES not in ask(cloud, "Write a haiku about autumn rain.")


def test_a_newer_fact_replaces_the_old_one_until_its_chat_is_deleted(cloud):
    cloud.told(BEAN, scope=FIRST)
    noted(cloud)
    moved = "Our dog Mr. Bean now lives with my sister."
    cloud.provider.notes[moved] = [("about", "The user's dog Mr. Bean lives with their sister.", (DOG,))]
    newer = cloud.told(moved, scope=FIRST)
    noted(cloud)
    assert texts(cloud) == ["The user's dog Mr. Bean lives with their sister."]
    assert DOG not in ask(cloud, "Do I have a pet?")
    archive(cloud, newer).unlink()
    settle(cloud)
    assert texts(cloud) == [DOG]
    assert not (cloud.state / notes.DIRECTORY / record_name(newer)).exists()


def test_facts_stay_with_their_connection_and_folder(cloud, tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    cloud.told(BEAN, scope=FIRST, folder=folder)
    cloud.told("My cat is called Localcat.", scope="local")
    cloud.told("My cat is called Othercat.", scope=SECOND)
    ask(cloud, "Is there a pet?", folder=folder)
    noted(cloud)
    assert not any("Localcat" in text or "Othercat" in text for text in cloud.provider.read)
    assert DOG in ask(cloud, "Do I have a pet?", folder=folder)
    index = cloud.memory._index
    assert index.known(scope=FIRST, any_folder=False) == [] == index.known(scope="local")
    assert [item.fact.text for item in index.known(scope=FIRST)] == [DOG]
    assert DOG not in ask(cloud, "What do you know about me?")
    assert DOG not in ask(cloud, "What do you know about me?", scope="local")


@pytest.mark.parametrize("how", ["delete", "exclude", "off"])
def test_facts_disappear_with_their_chat(cloud, how):
    identity = cloud.told(BEAN, scope=FIRST)
    noted(cloud)
    record = cloud.state / notes.DIRECTORY / record_name(identity)
    assert record.is_file()
    if how == "delete":
        archive(cloud, identity).unlink()
    elif how == "exclude":
        cloud.memory.exclude(identity, True)
    else:
        cloud.memory.select(enabled=False)
    assert cloud.memory._refresh(None, 10) and not record.exists() and cloud.memory.facts() == []
    assert "Mr. Bean" not in ask(cloud, "What do you know about me?")


def test_a_message_with_a_key_is_never_read_or_noted(cloud):
    secret = "My dog wears the label qqzz-7781-synthetic now."
    cloud.told(secret, BEAN, scope=FIRST)
    cloud.provider.notes[BEAN] = [("about", "The user's dog wears qqzz-7781-synthetic.", ()), ("about", DOG, ())]
    noted(cloud)
    assert cloud.provider.read == [BEAN] and texts(cloud) == [DOG]


def test_forgetting_removes_the_fact_and_what_was_said_but_not_the_chat(cloud):
    told = cloud.told(BEAN, scope=FIRST)
    same = cloud.told("Mr. Bean, my dog, is asleep.", scope=FIRST)
    cloud.told(DATABASE, scope=FIRST)
    fact = noted(cloud)[-1]
    before = archive(cloud, told).read_bytes(), archive(cloud, same).read_bytes()
    assert cloud.memory.forget(fact["id"])
    assert texts(cloud) == [DECISION]
    assert (archive(cloud, told).read_bytes(), archive(cloud, same).read_bytes()) == before
    for question in ("Do I have a pet?", "How is my dog?", "What do you know about me?"):
        assert "Bean" not in ask(cloud, question)
    # Nothing that was forgotten is kept in readable form.
    for path in (cloud.state / "memory_forgotten_v1.json", *(cloud.state / notes.DIRECTORY).glob("*.json")):
        assert "Bean" not in path.read_text(encoding="utf-8")


def test_forgotten_things_stay_gone_after_a_restart_and_switching_memory_off(cloud):
    cloud.told(BEAN, scope=FIRST)
    cloud.memory.forget(noted(cloud)[0]["id"])
    cloud.memory.select(enabled=False)
    settle(cloud)
    cloud.memory.close()
    state = cloud.state
    chats = compose(state)
    try:
        chats.memory.select(enabled=True)
        settle(chats)
        cloud.provider.asked.clear()
        assert "Bean" not in ask(chats, "Do I have a pet?")
        assert noted(chats) == [] and BEAN not in cloud.provider.read
    finally:
        chats.close()


def test_saying_it_again_later_is_new(cloud):
    cloud.told(BEAN, scope=FIRST)
    cloud.memory.forget(noted(cloud)[0]["id"])
    assert "Bean" not in ask(cloud, "Do I have a pet?")
    cloud.told(BEAN, scope=FIRST)
    assert [fact["text"] for fact in noted(cloud)] == [DOG]
    assert DOG in ask(cloud, "Do I have a pet?")


def test_forgetting_also_leaves_notes_that_a_chat_already_quoted(cloud):
    cloud.told(BEAN, scope=FIRST)
    fact = noted(cloud)[0]
    service = cloud.chat("Do I have a pet?", scope=FIRST)
    assert DOG in service.inference.request
    cloud.memory.forget(fact["id"])
    service.run("Thanks, and what should I cook?")
    assert "Bean" not in json.dumps(service.inference.requests[-1])


def test_nothing_is_forgotten_if_it_cannot_be_saved(cloud, monkeypatch):
    cloud.told(BEAN, scope=FIRST)
    fact = noted(cloud)[0]
    monkeypatch.setattr(cloud.memory._forgotten._store, "save", lambda value: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        cloud.memory.forget(fact["id"])
    assert texts(cloud) == [DOG]


def test_an_unreadable_forgotten_list_keeps_memory_off(tmp_path):
    state = tmp_path / "state"
    JsonStore(state / "memory_forgotten_v1.json").save({"version": 1, "items": [{"until": 5}]})
    chats = compose(state)
    try:
        assert chats.settings.load_error and not chats.settings.enabled
    finally:
        chats.close()


def test_the_daily_limit_stops_reading_until_the_next_day(cloud):
    cloud.provider.tokens = notes.DAILY_TOKENS
    cloud.told(BEAN, scope=FIRST)
    noted(cloud)
    cloud.told(DATABASE, scope=FIRST)
    noted(cloud)
    assert cloud.provider.read == [BEAN]
    used = JsonStore(cloud.state / "memory_usage_v1.json")
    used.save(dict(used.load(), day=(datetime.now() - timedelta(days=1)).date().isoformat()))
    ask(cloud, "Good morning.")
    noted(cloud)
    assert DATABASE in cloud.provider.read


def test_an_unusable_answer_is_not_paid_for_twice_and_an_outage_waits(cloud):
    cloud.provider.broken = "I cannot help with that."
    cloud.told(BEAN, scope=FIRST)
    assert noted(cloud) == [] and len(cloud.provider.asked) == 1
    cloud.provider.broken = ConnectionError("synthetic outage")
    cloud.told(DATABASE, scope=FIRST)
    deadline = monotonic() + 5
    while not cloud.memory._note_failures:
        assert monotonic() < deadline
        sleep(.01)
    sleep(.2)
    assert len(cloud.provider.asked) == 2 and cloud.memory._note_retry - monotonic() > 30
    cloud.provider.broken, cloud.memory._note_retry = None, 0
    cloud.memory.settled()
    assert [fact["text"] for fact in noted(cloud)] == [DECISION]


def test_only_notes_that_belong_to_a_message_are_accepted():
    messages = [("a" * 64, "2026-12-27T10:00:00+00:00", BEAN)]
    good = {"message": 1, "kind": "about", "text": DOG, "replaces": ["unknown"]}
    bad = [dict(good, message=2), dict(good, message=True), dict(good, kind="order"), dict(good, text="x" * 900),
           dict(good, text=5), "note", dict(good, text="The user's key is sk-proj-" + "a1B2" * 12)]
    found = notes.read(json.dumps({"notes": [good, *bad]}), messages, [])
    assert [(fact.text, fact.replaces, fact.source) for fact in found] == [(DOG, (), "a" * 64)]
    for answer in ("", "no", "[]", '{"notes": 3}', None):
        with pytest.raises(ValueError):
            notes.read(answer, messages, [])


def test_the_request_uses_the_small_model_and_falls_back_to_the_chosen_one(monkeypatch):
    import httpx
    import openai
    from app.inference.openai_backend import OpenAIResponsesInferenceEngine
    from tests.test_openai_phase1 import config
    seen = []

    def respond(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        if body["model"] == notes.MODEL and len(seen) > 1:
            return httpx.Response(404, json={"error": {"message": "missing", "type": "invalid_request_error"}})
        return httpx.Response(200, json={"id": "resp_1", "object": "response", "created_at": 1, "model": body["model"],
            "status": "completed", "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
            "output": [{"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": '{"notes":[]}', "annotations": []}]}]})
    factory = openai.DefaultAsyncHttpxClient
    monkeypatch.setattr(openai, "DefaultAsyncHttpxClient",
                        lambda **options: factory(transport=httpx.MockTransport(respond), **options))
    engine = OpenAIResponsesInferenceEngine(config(), api_key="synthetic-key")
    try:
        scope = engine.processing_recipient()[0]
        request = notes.request([("a", "2026-12-27", BEAN)], [])
        assert engine.read_facts(request, notes.SCHEMA, scope=scope) == ('{"notes":[]}', 12)
        path, body = seen[0]
        assert path == "/v1/responses" and body["model"] == notes.MODEL and body["store"] is False
        assert body["input"] == request and body["max_output_tokens"] <= 4096 and "tools" not in body
        assert body["text"]["format"]["schema"] == notes.SCHEMA
        other = next(profile.id for profile in engine.catalog.profiles if profile.id != notes.MODEL)
        engine.catalog.select(other)
        scope = engine.processing_recipient()[0]
        assert engine.read_facts(request, notes.SCHEMA, scope=scope)[1] == 12
        assert [body["model"] for _, body in seen[1:]] == [notes.MODEL, other]
        with pytest.raises(Exception, match="recipient changed"):
            engine.read_facts(request, notes.SCHEMA, scope=SECOND)
        assert len(seen) == 3
    finally:
        engine.close()


def test_encrypted_facts_are_deleted_with_their_chat_and_unreadable_when_locked(tmp_path, monkeypatch):
    (tmp_path / "installation").mkdir()
    monkeypatch.setattr(Echo, "mode", "cloud", raising=False)
    monkeypatch.setattr(Echo, "cloud", Reader(), raising=False)
    with profile(tmp_path) as manager:
        chats = compose(manager.session.storage_path("state"), manager.session)
        identity = chats.told(BEAN, scope=FIRST)
        assert [fact["text"] for fact in noted(chats)] == [DOG]
        key = f"state/{notes.DIRECTORY}/{record_name(identity)}"
        with manager.session.operation() as vault:
            assert vault.record_exists(key)
        saved = [path for path in (tmp_path / "first").rglob("*") if path.is_file() and path.name != ".lease"]
        assert saved and not any(b"Mr. Bean" in path.read_bytes() for path in saved)
        manager.delete_records([archive(chats, identity).key])
        with manager.session.operation() as vault:
            assert not vault.record_exists(key)
        manager.lock()
        assert chats.memory.facts() == [] and not chats.memory._note_thread.is_alive()


def test_a_message_is_read_even_if_the_reader_looks_just_before_it_is_known(cloud, monkeypatch):
    original = cloud.memory._pause_notes

    def slow():
        sleep(.1)  # The background reader gets time to look in between.
        original()
    monkeypatch.setattr(cloud.memory, "_pause_notes", slow)
    cloud.told(BEAN, scope=FIRST)
    assert [fact["text"] for fact in noted(cloud)] == [DOG]

    look, looks = cloud.memory._index.unnoted, []

    def look_then_turn_ends(*args, **options):
        batch = look(*args, **options)
        looks.append(batch)
        if len(looks) == 1:
            cloud.memory.settled()  # A turn ends after the reader looked, before it stops.
            assert cloud.memory._refresh(None, 10)
        return batch
    monkeypatch.setattr(cloud.memory._index, "unnoted", look_then_turn_ends)
    cloud.memory.settled()
    deadline = monotonic() + 5
    while len(looks) < 2 and monotonic() < deadline:
        sleep(.01)
    assert looks[0] is None and len(looks) > 1
