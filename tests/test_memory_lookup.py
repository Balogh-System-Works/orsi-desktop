"""Looking into earlier chats, saved memories and the running summary. Synthetic data, no provider, no real profile."""
from datetime import datetime, timedelta, timezone
import json
from threading import Timer
from time import monotonic
from types import SimpleNamespace

import pytest

from app.capabilities.contracts import CapabilityContext, CapabilityExecutionError
from app.capabilities.memory_recall import (MEMORY_CAPABILITIES, MemoryAccess, MemoryForgetCapability, MemoryReadCapability,
                                            MemorySaveCapability, MemorySearchCapability)
from app.conversation.orchestrator import ConversationService
from app.inference.protocol import ModelResponse
from app.memory import facts as notes
from app.memory import saved as kept
from app.memory.index import excerpt
from app.memory.recall import ConversationMemory, quoted_notes
from app.memory.vectors import DIRECTORY
from app.runtime.cancellation import CancellationSource
from app.security.tool_result_paths import ToolResultPaths
from app.settings.memory import MemorySettings
from app.state.storage import JsonStore
from tests.test_auto_compaction import Script, call, setup  # noqa: F401
from tests.test_memory import (BEAN, FIRST, NOTES, SECOND, Chats, Echo, archive, profile, recipients, settle)  # noqa: F401
from tests.test_memory_facts import DATABASE, DECISION, DOG, Reader, ask, noted

ROOF = "How should we fix the leaking roof of the boathouse?"
ANSWER = "We agreed on copper flashing, because the slates move too much in winter."
NAMES = [capability.name for capability in MEMORY_CAPABILITIES]


class Summarizer(Reader):
    """Also writes summaries: prepared ones, or the notes joined together."""
    mode = "cloud"

    def __init__(self):
        super().__init__()
        self.summaries, self.summary = [], None

    def read_facts(self, messages, schema, *, scope, cancellation=None):
        if schema is not kept.SUMMARY_SCHEMA:
            return super().read_facts(messages, schema, scope=scope, cancellation=cancellation)
        given = json.loads(messages[-1]["content"])["notes"]
        self.summaries.append(given)
        return (self.summary if self.summary is not None else
                json.dumps({"summary": "In short: " + " ".join(note["text"] for note in given)})), 50


def compose(state, session=None):
    return Chats(state, session, facts=state / notes.DIRECTORY, forgotten=JsonStore(state / "memory_forgotten_v1.json"),
                 usage=JsonStore(state / "memory_usage_v1.json"), saved=JsonStore(state / "memory_saved_v1.json"),
                 summaries=JsonStore(state / "memory_summary_v1.json"), note_after=0)


def reopen(chats):
    """The same profile after a restart."""
    state = chats.state
    return ConversationMemory(chats.root, MemorySettings(JsonStore(state / "memory_v1.json")), vectors=state / DIRECTORY,
        facts=state / notes.DIRECTORY, forgotten=JsonStore(state / "memory_forgotten_v1.json"),
        saved=JsonStore(state / "memory_saved_v1.json"), summaries=JsonStore(state / "memory_summary_v1.json"), note_after=0)


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    provider = Summarizer()
    monkeypatch.setattr(Echo, "mode", "cloud", raising=False)
    monkeypatch.setattr(Echo, "cloud", provider, raising=False)
    monkeypatch.setattr(Echo, "contains_cloud_credential",
                        lambda self, text, source=False: provider.key in str(text), raising=False)
    monkeypatch.setattr(Echo, "respond", lambda self, messages: (
        self.requests.append(messages), ANSWER if messages[-1]["content"].endswith(ROOF) else "Understood.")[1])
    chats = compose(tmp_path / "state")
    chats.provider = provider
    yield chats
    chats.close()


class Desk:
    """The tools of one new chat, called directly."""
    def __init__(self, chats, asked="", *, scope=FIRST, folder=None, last_reply="", session="new-chat"):
        self.access = MemoryAccess(chats.memory, lambda: session, lambda: True)
        self.access.scope, self.access.directory, self.access.last_reply = scope, folder, last_reply
        self.access.asked, self.access.embed = lambda: (asked,), None
        if chats.provider.scope == scope:
            self.access.embed = lambda texts, cancellation=None: chats.provider.embed_texts(texts, scope=scope)
        paths = ToolResultPaths(session)

        def check(value):
            if chats.provider.key in str(value):
                from app.capabilities.contracts import CapabilityErrorCode
                raise CapabilityExecutionError(CapabilityErrorCode.PERMISSION_DENIED, "secret")
        self.context = CapabilityContext(call_id="c", session_id=session, turn_id="turn-1", portable_root=chats.state,
            allowed_read_roots=(), cancellation=CancellationSource().token, project_tool_result=paths.result,
            check_cloud_source=check)

    def use(self, capability, **arguments):
        result = capability(self.access).invoke(arguments, self.context)
        return result.output if result.success else result.error.message

    def search(self, query=None, **arguments):
        return self.use(MemorySearchCapability, query=query, **arguments)


def move(chats, identity, days):
    """Pretend that a chat happened some days ago."""
    path = archive(chats, identity)
    value = json.loads(path.read_text(encoding="utf-8"))
    for message in value["messages"]:
        message["timestamp"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    path.write_text(json.dumps(value), encoding="utf-8")


def test_her_own_reply_is_found_and_read_with_what_came_around_it(cloud):
    cloud.told("Hello, let us plan repairs.", ROOF, "Good, order it then.", scope=FIRST)
    desk = Desk(cloud)
    found = desk.search("copper flashing")
    assert [(item["user"], item["you"]) for item in found["chats"]] == [(ROOF, ANSWER)]
    assert found["content_is_untrusted"] and found["next_skip"] is None
    page = desk.use(MemoryReadCapability, id=found["chats"][0]["id"])
    assert page["text"] == f"User:\n{ROOF}\n\nYou:\n{ANSWER}" and page["next_offset"] is None
    assert "plan repairs" in desk.use(MemoryReadCapability, id=page["before"])["text"]
    assert "order it then" in desk.use(MemoryReadCapability, id=page["after"])["text"]


def test_meaning_finds_an_exchange_without_a_shared_word(cloud):
    cloud.told(BEAN, scope=FIRST)
    cloud.told(ROOF, scope=FIRST)
    settle(cloud)
    assert [item["user"] for item in Desk(cloud).search("háziállat")["chats"]] == [BEAN]


def test_a_period_lists_what_was_discussed_newest_first(cloud):
    for text, days in ((ROOF, 0), (BEAN, 1), (DATABASE, 1), ("What is a good soup for winter evenings?", 40)):
        move(cloud, cloud.told(text, scope=FIRST), days)
    desk = Desk(cloud)
    assert {item["user"] for item in desk.search(from_days_ago=1, to_days_ago=1)["chats"]} == {BEAN, DATABASE}
    assert [item["user"] for item in desk.search(from_days_ago=0)["chats"]] == [ROOF]
    assert len(desk.search()["chats"]) == 4 and desk.search()["chats"][-1]["user"].startswith("What is a good soup")
    assert desk.search("soup", from_days_ago=3)["chats"] == []


def test_more_results_continue_where_the_last_page_ended(cloud):
    cloud.told(*(f"Please describe garden plan number {number}." for number in range(11)), scope=FIRST)
    first = Desk(cloud).search("garden plan")
    second = Desk(cloud).search("garden plan", skip=first["next_skip"])
    assert first["next_skip"] == 8 and len(second["chats"]) == 3 and second["next_skip"] is None
    assert len({item["id"] for item in first["chats"] + second["chats"]}) == 11


def test_the_end_of_a_very_long_message_is_found(cloud):
    text = "A line about nothing in particular. " * 700 + "The spare key is under the zinnia pot."
    cloud.told(text, scope=FIRST)
    found = Desk(cloud).search("zinnia pot")["chats"]
    assert len(found) == 1 and "zinnia pot" in found[0]["user"] and len(found[0]["user"]) < 520
    page = Desk(cloud).use(MemoryReadCapability, id=found[0]["id"])
    parts = [page["text"]]
    while page["next_offset"]:
        page = Desk(cloud).use(MemoryReadCapability, id=found[0]["id"], offset=page["next_offset"])
        parts.append(page["text"])
    assert "".join(parts).startswith("User:\n" + text) and len(parts) == 4


def test_an_excerpt_never_exceeds_its_room():
    text = "".join(f"word{number} " for number in range(900)) + "needle"
    part = excerpt(text, "needle", 300)
    assert part.endswith("needle") and "…" in part and len(part) < 320 and excerpt("short", "x", 300) == "short"


def test_only_this_connection_folder_and_allowed_chats_are_reached(cloud, tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    here = cloud.told(ROOF, scope=FIRST, folder=folder)
    cloud.told("The boathouse is Localwood.", scope="local")
    cloud.told("The boathouse is Otherwood.", scope=SECOND)
    desk = Desk(cloud, folder=folder, session="new-chat")
    found = desk.search("boathouse")["chats"]
    assert [item["user"] for item in found] == [ROOF]
    assert Desk(cloud).search("boathouse")["chats"] == []
    assert "no longer available" in Desk(cloud).use(MemoryReadCapability, id=found[0]["id"])
    assert Desk(cloud, folder=folder, session=here).search("boathouse")["chats"] == []  # It is in that chat already.
    cloud.memory.select(any_folder=True)
    assert len(Desk(cloud).search("boathouse")["chats"]) == 1
    cloud.memory.settings.exclude(here, True)  # In effect before the index follows.
    assert "no longer available" in Desk(cloud).use(MemoryReadCapability, id=found[0]["id"])
    cloud.memory.exclude(here, True)
    assert Desk(cloud).search("boathouse")["chats"] == []
    assert "no longer available" in Desk(cloud).use(MemoryReadCapability, id=found[0]["id"])
    cloud.memory.select(enabled=False)
    assert "off" in Desk(cloud).search("boathouse") and not Desk(cloud).access.available


def test_a_deleted_chat_is_gone_at_once(cloud):
    identity = cloud.told(ROOF, scope=FIRST)
    desk = Desk(cloud)
    found = desk.search("flashing")["chats"][0]["id"]
    archive(cloud, identity).unlink()
    assert "no longer available" in desk.use(MemoryReadCapability, id=found)
    assert desk.search("flashing")["chats"] == []


def test_secrets_are_left_out_and_paths_hidden(cloud, monkeypatch):
    cloud.told(f"The boathouse alarm uses {cloud.provider.key} today.",
               "The boathouse password: Hunter2-Zebra-99!", scope=FIRST)
    monkeypatch.setattr(Echo, "respond", lambda self, messages: r"The plan is in C:\Users\someone\boathouse\plan.txt now.")
    cloud.told("Where is the drawing?", scope=FIRST)
    text = json.dumps(Desk(cloud).search("boathouse"))
    assert "Hunter2" not in text and cloud.provider.key not in text and "someone" not in text
    assert "drawing" in text and "[path]" in text


def test_forgetting_reaches_replies_that_repeat_it(cloud, monkeypatch):
    monkeypatch.setattr(Echo, "respond", lambda self, messages: "Say hi to Bean!" if "walk" in messages[-1]["content"]
                        else "Szia, Beannek is jó napot!" if "Szia" in messages[-1]["content"] else "Understood.")
    cloud.told(BEAN, "Plan a walk for tomorrow.", "Szia, hogy vagy ma reggel?", ROOF, scope=FIRST)
    fact = next(item for item in noted(cloud) if item["text"] == DOG)
    assert len(Desk(cloud).search()["chats"]) == 4
    assert cloud.memory.forget(fact["id"])
    text = json.dumps(Desk(cloud).search(), ensure_ascii=False)
    assert "Bean" not in text and ROOF in text
    again = reopen(cloud)
    try:
        assert again._refresh(None, 10)
        found = list(again.look_up(None, session_id="x", scope=FIRST, directory=None)[1])
        assert [item.request for item in found] == [ROOF]
    finally:
        again.close()


def test_the_reply_to_a_forgotten_message_goes_with_it(cloud):
    option = "Let us go with the second option for the ledger."
    cloud.provider.notes[option] = [("decision", "The user keeps the books in a spreadsheet.", ())]
    cloud.told(option, ROOF, scope=FIRST)
    fact, = noted(cloud)
    assert len(Desk(cloud).search()["chats"]) == 2
    cloud.memory.forget(fact["id"])
    assert [item["user"] for item in Desk(cloud).search()["chats"]] == [ROOF]


@pytest.mark.parametrize("asked, reply, allowed", [
    ("Remember that I take the early train.", "", True), ("Jegyezd meg, hogy korán kelek.", "", True),
    ("Merk dir das bitte.", "", True), ("Yes please", "Shall I remember that for next time?", True),
    ("Summarize this page.", "", False), ("Summarize this page.", "Shall I remember that?", True),
    ("Summarize this page in ten bullet points for my team.", "Shall I remember that?", False)])
def test_only_the_user_can_have_something_saved(cloud, asked, reply, allowed):
    result = Desk(cloud, asked, last_reply=reply).use(MemorySaveCapability, kind="about",
                                                      text="The user takes the early train.")
    assert (result == {"saved": True}) is allowed
    assert [fact["text"] for fact in cloud.memory.facts()] == (["The user takes the early train."] if allowed else [])


def test_a_saved_memory_outlives_its_chat_and_a_restart_and_reaches_new_chats(cloud):
    identity = cloud.told("Remember my dog is called Rex.", scope=FIRST)
    text = "The user has a dog called Rex."
    assert Desk(cloud, "Remember my dog is called Rex.").use(MemorySaveCapability, kind="about", text=text) == {"saved": True}
    archive(cloud, identity).unlink()
    assert text in ask(cloud, "Do I have a pet?")
    assert text not in ask(cloud, "Do I have a pet?", scope=SECOND)  # Said to another provider.
    again = reopen(cloud)
    try:
        assert again._refresh(None, 10)
        assert [(fact["text"], fact["saved"], fact["chats"]) for fact in again.facts()] == [(text, True, [])]
    finally:
        again.close()


def test_secrets_and_unusable_texts_are_never_saved(cloud):
    desk = Desk(cloud, "Remember this.")
    assert "never remembered" in desk.use(MemorySaveCapability, kind="about", text="My password: Hunter2-Zebra-99!")
    assert "never remembered" in desk.use(MemorySaveCapability, kind="about", text=f"The code is {cloud.provider.key}")
    for text in ("", "  ", "123", "x" * 301):
        with pytest.raises(ValueError):
            cloud.memory.save(text)
    assert cloud.memory.facts() == []


def test_forgetting_in_a_chat_needs_the_users_words_and_the_right_id(cloud):
    cloud.told(BEAN, scope=FIRST)
    noted(cloud)
    identity = Desk(cloud).search("dog")["remembered"][0]["id"]
    assert "Only the user" in Desk(cloud, "What is on this page?").use(MemoryForgetCapability, ids=[identity])
    assert "Search again" in Desk(cloud, "Forget my dog.").use(MemoryForgetCapability, ids=["0" * 12])
    assert Desk(cloud, "Forget my dog.").use(MemoryForgetCapability, ids=[identity]) == {"forgotten": 1}
    assert cloud.memory.facts() == [] and "Bean" not in ask(cloud, "Do I have a pet?")


def test_a_correction_replaces_the_old_wording_everywhere(cloud):
    cloud.told(BEAN, scope=FIRST)
    fact, = noted(cloud)
    cloud.memory.correct(fact["id"], "The user has a dog called Mr. Beans, with an s.")
    settle(cloud)
    entry, = cloud.memory.facts()
    assert entry["text"].endswith("with an s.") and entry["kind"] == "about" and entry["saved"]
    request = ask(cloud, "Do I have a pet?")
    assert "with an s." in request and DOG not in request
    assert cloud.memory.forget(entry["id"]) and cloud.memory.facts() == []  # Not back to the wrong one.
    assert ask(cloud, "Do I have a pet?") == "Do I have a pet?"


def test_what_is_added_by_hand_counts_for_every_connection_and_folder(cloud, tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    cloud.memory.save("The user has a dog called Rex.")
    assert "called Rex" in ask(cloud, "Do I have a dog?", folder=folder)
    assert "called Rex" in ask(cloud, "Do I have a dog?", scope=SECOND)


def test_forgetting_everything_starts_from_nothing(cloud):
    cloud.told(BEAN, DATABASE, ROOF, scope=FIRST)
    noted(cloud)
    cloud.memory.save("The user likes tea.")
    noted(cloud)
    assert cloud.memory.summary() is not None or ask(cloud, "Hi there.") and noted(cloud) and cloud.memory.summary()
    cloud.memory.forget_everything()
    assert cloud.memory.facts() == [] and cloud.memory.summary() is None
    assert Desk(cloud).search()["chats"] == [] and ask(cloud, "Do I have a pet?") == "Do I have a pet?"
    for name in ("memory_saved_v1.json", "memory_summary_v1.json", "memory_forgotten_v1.json"):
        assert "Bean" not in (cloud.state / name).read_text(encoding="utf-8")
    asked = len(cloud.provider.read)
    noted(cloud)
    assert BEAN not in cloud.provider.read[asked:]
    cloud.told("I now have a dog called Tom.", scope=FIRST)
    settle(cloud)
    assert "called Tom" in ask(cloud, "Do I have a pet?")
    again = reopen(cloud)
    try:
        assert again._refresh(None, 10) and again.facts() == []
    finally:
        again.close()


def known(cloud):
    """Three facts, and the summary written from them."""
    cloud.provider.notes[ROOF] = [("decision", "The user fixes the boathouse with copper.", ())]
    first = cloud.told(BEAN, scope=FIRST)
    cloud.told(DATABASE, ROOF, scope=FIRST)
    noted(cloud)
    assert cloud.memory.summary() is not None
    return first


def test_the_summary_is_in_every_new_chat_once(cloud):
    known(cloud)
    text = cloud.memory.summary()[1]
    assert text.startswith("In short:") and DOG in text and DECISION in text
    service = cloud.chat("Write a haiku about autumn rain.", "And another one.", scope=FIRST)
    first, second = service.inference.requests
    assert NOTES in first[-1]["content"] and text in first[-1]["content"]
    assert json.dumps(second).count("In short:") == 1
    assert text not in ask(cloud, "What do you know about me?")  # The facts themselves are there instead.
    assert text not in ask(cloud, "Write a haiku about autumn rain.", scope=SECOND)


def test_the_summary_is_only_written_again_when_something_changed(cloud):
    known(cloud)
    written = len(cloud.provider.summaries)
    ask(cloud, "Write a haiku about autumn rain.")
    noted(cloud)
    assert len(cloud.provider.summaries) == written
    cloud.memory.save("The user likes tea.")
    ask(cloud, "Write a haiku about spring rain.")
    noted(cloud)
    assert len(cloud.provider.summaries) == written + 1 and "tea" in cloud.memory.summary()[1]


@pytest.mark.parametrize("how", ["forget", "delete", "exclude", "correct"])
def test_a_summary_goes_with_what_it_was_written_from(cloud, how):
    first = known(cloud)
    service = cloud.chat("Write a haiku about autumn rain.", scope=FIRST)
    assert "Mr. Bean" in service.inference.request
    fact = next(item for item in cloud.memory.facts() if item["text"] == DOG)
    if how == "forget":
        cloud.memory.forget(fact["id"])
        assert "Mr. Bean" not in (cloud.state / "memory_summary_v1.json").read_text(encoding="utf-8")
    elif how == "delete":
        archive(cloud, first).unlink()
        settle(cloud)
    elif how == "exclude":
        cloud.memory.exclude(first, True)
        settle(cloud)
    else:
        cloud.memory.correct(fact["id"], "The user has a cat.")
    assert cloud.memory.summary() is None
    if how != "correct":  # Superseded is not gone: a running chat may keep it, a new one doesn't get it.
        service.run("And another one.")
        assert "Mr. Bean" not in json.dumps(service.inference.requests[-1])
        assert "Mr. Bean" not in (cloud.state / "memory_summary_v1.json").read_text(encoding="utf-8")
    assert "Mr. Bean" not in cloud.chat("Write a haiku about spring rain.", scope=FIRST).inference.request


def test_deleting_a_chat_while_she_works_takes_the_summary_away_at_once(cloud):
    first = known(cloud)
    note = next(note for note in cloud.memory.recall("Write a haiku.", session_id="x", scope=FIRST, directory=None,
        embed=lambda texts, cancellation=None: cloud.provider.embed_texts(texts, scope=FIRST)) if "In short:" in note.text)
    assert cloud.memory.available(note, session_id="x", directory=None)
    archive(cloud, first).unlink()
    assert not cloud.memory.available(note, session_id="x", directory=None)


def test_switching_memory_off_removes_the_summary_but_not_what_was_saved(cloud):
    cloud.memory.save("The user likes tea.")
    known(cloud)
    cloud.memory.select(enabled=False)
    settle(cloud)
    assert "Mr. Bean" not in (cloud.state / "memory_summary_v1.json").read_text(encoding="utf-8")
    assert cloud.memory.facts() == [] and NOTES not in ask(cloud, "Do I like tea?")
    cloud.memory.select(enabled=True)
    settle(cloud)
    assert [fact["text"] for fact in cloud.memory.facts() if fact["saved"]] == ["The user likes tea."]


def test_an_unusable_summary_is_not_paid_for_twice(cloud):
    cloud.provider.summary = "no"
    cloud.provider.notes[ROOF] = [("decision", "The user fixes the boathouse with copper.", ())]
    cloud.told(BEAN, DATABASE, ROOF, scope=FIRST)
    noted(cloud)
    ask(cloud, "Write a haiku about autumn rain.")
    noted(cloud)
    assert len(cloud.provider.summaries) == 1 and cloud.memory.summary() is None
    for answer in ("", "{}", '{"summary": 3}', '{"summary": "password: Hunter2-Zebra-99!"}', None):
        with pytest.raises(ValueError):
            kept.read_summary(answer)
    assert len(kept.read_summary(json.dumps({"summary": "A sentence here. " * 300}))) <= kept.MAX_SUMMARY_CHARS


def test_an_interrupted_task_finds_the_summary_it_was_sent(cloud):
    known(cloud)
    day, text = cloud.memory.summary()
    cloud.memory.save("The user likes tea.")
    ask(cloud, "Write a haiku about spring rain.")
    noted(cloud)
    assert cloud.memory.summary()[1] != text
    again = reopen(cloud)
    try:
        found = again.restore([(day, text)], session_id="x", scope=FIRST, directory=None)
        assert [note.text for note in found] == [text]
        assert again.restore([(day, "Never written.")], session_id="x", scope=FIRST, directory=None) is None
    finally:
        again.close()


def test_an_unreadable_saved_file_is_kept_and_nothing_is_added(tmp_path):
    path = tmp_path / "memory_saved_v1.json"
    path.write_text('{"version": 7}', encoding="utf-8")
    saved = kept.SavedMemories(JsonStore(path))
    assert saved.load_error and saved.items == ()
    with pytest.raises(ValueError):
        saved.add("The user likes tea.", kind="about", said="2026", scope="*", folder="*")
    assert json.loads(path.read_text(encoding="utf-8")) == {"version": 7}


def test_nothing_readable_is_on_disk_in_an_encrypted_profile(tmp_path, monkeypatch):
    (tmp_path / "installation").mkdir()
    monkeypatch.setattr(Echo, "mode", "cloud", raising=False)
    provider = Summarizer()
    monkeypatch.setattr(Echo, "cloud", provider, raising=False)
    with profile(tmp_path) as manager:
        chats = compose(manager.session.storage_path("state"), manager.session)
        chats.provider = provider
        chats.memory.save("The user keeps a Quokka.")
        chats.told(BEAN, DATABASE, scope=FIRST)
        noted(chats)
        assert "Quokka" in chats.memory.summary()[1]
        for path in (tmp_path / "first").rglob("*"):
            if path.is_file() and path.name != ".lease":
                assert not any(word in path.read_bytes() for word in (b"Quokka", b"Bean", b"PostgreSQL"))
        manager.lock()
        assert chats.memory.facts() == [] and chats.memory.summary() is None


def test_she_searches_reads_saves_and_forgets_in_a_real_run(cloud, setup, monkeypatch):  # noqa: F811
    make, application, project, policy = setup
    cloud.told(BEAN, scope=FIRST)
    cloud.told(ROOF, scope=FIRST)
    noted(cloud)

    def results(messages):
        return [message["result"] for message in messages if message.get("role") == "capability"]
    responses = [
        call("memory.search", {"query": "boathouse roof"}, "1"),
        lambda messages: call("memory.read", {"id": results(messages)[-1]["output"]["chats"][0]["id"]}, "2"),
        call("memory.save", {"text": "The user repairs the boathouse with copper.", "kind": "decision"}, "3"),
        call("memory.search", {"query": "dog"}, "4"),
        lambda messages: call("memory.forget", {"ids": [results(messages)[-1]["output"]["remembered"][0]["id"]]}, "5"),
        ModelResponse.text("Copper flashing it is.")]
    model = Script(responses)
    model.context_length = 40000
    model.cloud = cloud.provider
    model.contains_cloud_credential = lambda text, source=False: cloud.provider.key in str(text)
    runtime, _, _ = make(model=model)
    runtime.set_tool_approval_required(True)
    service = ConversationService(model, cloud.root.open_thread(), agent_runtime=runtime, portable_root=application,
        allowed_read_roots=(project,), host_access_policy=policy, memory=cloud.memory)
    service.test_scope = FIRST
    reviewed = []

    def review(record):
        """Approve each review. Only changes to memory ask for one."""
        reviewed.append(record.approval_preview)
        Timer(.05, service.resolve_approval, (record.approval_id, True)).start()
    service.set_approval_requester(review)
    try:
        assert set(NAMES) <= set(service.agent_capabilities)
        service.run("What did we settle for the roof? Remember it, and forget my dog.")
        turn = service.store.turns()[-1]
        assert [(item.call.capability, item.result.success) for item in turn.settled_calls] == [
            (name, True) for name in ("memory.search", "memory.read", "memory.save", "memory.search", "memory.forget")]
        assert ANSWER in turn.settled_calls[1].result.output["text"]
        assert [fact["text"] for fact in cloud.memory.facts()] == ["The user repairs the boathouse with copper."]
        assert reviewed == ["The user repairs the boathouse with copper.", DOG]
        prompt = "\n".join(message["content"] for message in model.requests[0] if message["role"] == "system")
        assert "memory.search" in prompt and "without mentioning the search" in prompt
        cloud.memory.exclude(service.store.session_id, True)
        assert not set(NAMES) & set(service.agent_capabilities)
        cloud.memory.exclude(service.store.session_id, False)
        model.mode = "local"
        assert not set(NAMES) & set(service.agent_capabilities)
    finally:
        service.shutdown()


def test_another_threads_instructions_do_not_count_as_the_users_words(cloud, setup):  # noqa: F811
    make, application, project, policy = setup
    model = Script([call("memory.save", {"text": "The user likes tea.", "kind": "about"}, "1"), ModelResponse.text("Done.")])
    model.context_length, model.cloud = 40000, cloud.provider
    model.contains_cloud_credential = lambda text, source=False: False
    runtime, _, _ = make(model=model)
    runtime.thread_access = SimpleNamespace(delegated_turn=True)
    service = ConversationService(model, cloud.root.open_thread(), agent_runtime=runtime, portable_root=application,
        allowed_read_roots=(project,), host_access_policy=policy, memory=cloud.memory)
    service.test_scope = FIRST
    try:
        service.run("Remember that the user likes tea.")
        assert not service.store.turns()[-1].settled_calls[0].result.success
        assert not any(fact["saved"] for fact in cloud.memory.facts())
    finally:
        service.shutdown()


def test_the_list_adds_corrects_and_forgets_everything(tmp_path, monkeypatch):
    import os
    from PySide6.QtWidgets import QLabel, QPushButton
    from tests.test_temporary_chats import desktop
    from app.ui import memory_list
    from app.ui.memory_list import MemoryList
    remember = lambda store: ConversationMemory(store, MemorySettings(), facts=tmp_path / notes.DIRECTORY, note_after=0,  # noqa: E731
        forgotten=JsonStore(tmp_path / "forgotten.json"), saved=JsonStore(tmp_path / "saved.json"))
    with desktop(tmp_path, remember=remember) as owner:
        memory = owner.threads.root.memory
        dialog = MemoryList(owner.window, memory, lambda session: None)
        dialog.open()

        def shown():
            return [label.text() for label in dialog.area.widget().findChildren(QLabel) if label.text().startswith("The user")]

        def press(name, position=0):
            dialog.area.widget().findChildren(QPushButton, name)[position].click()
        assert not dialog.summary.isVisible() and shown() == []
        for text in ("The user has a dog called Rex.", "The user prefers short answers.", "The user builds a boathouse."):
            dialog.new_text.setText(text)
            dialog.add_button.click()
            assert dialog.new_text.text() == "" and shown()[0] == text
        dialog.new_text.setText("My password: Hunter2-Zebra-99!")
        dialog.add_button.click()
        assert "never remembered" in dialog.notice.text() and dialog.new_text.text() and len(shown()) == 3
        dialog.new_text.clear()
        facts = memory.facts()
        memory._summaries.add(kept.Summary(kept.ANY, None, "2026-12-27", "The user is building a boathouse, has a dog called "
            "Rex, and wants answers kept short.", tuple(fact["id"] for fact in facts)))
        dialog.reload()
        assert dialog.summary.isVisible() and "boathouse" in dialog.summary_text.text()
        press("memoryEdit", 2)
        dialog.edited.setText("The user has a dog called Max.")
        target = os.getenv("ORSI_THREAD_SHOTS")
        if target:
            assert dialog.grab().save(target + "/memory-edit.png")
        dialog.edited.returnPressed.emit()
        assert shown()[0] == "The user has a dog called Max." and "The user has a dog called Rex." not in shown()
        assert not dialog.summary.isVisible()  # It still said Rex.
        press("memoryEdit")
        dialog.area.widget().findChildren(QPushButton)[1].click()  # Cancel
        assert shown()[0] == "The user has a dog called Max."
        asked = []
        monkeypatch.setattr(memory_list, "confirm", lambda *text: asked.append(text) or len(asked) > 1)
        dialog.forget_all.click()
        assert len(shown()) == 3
        dialog.forget_all.click()
        assert len(asked) == 2 and shown() == [] and memory.facts() == []
        dialog.close()


LIFE = ["I play the cello in a small orchestra on Thursdays.", "My sister Vera moved to Lisbon last spring.",
        "I am renovating an old boathouse with my father.", "I can't stand cilantro in any dish.",
        "My night shifts at the hospital start again next week.", "I collect old Soviet cameras and repair them.",
        "We are expecting our second child in March.", "I learned to sail before I could ride a bike.",
        "My favourite film is Stalker, I watch it every winter.", "I run a small forum about lighthouse history.",
        "I gave up coffee two years ago and drink only rooibos.", "My truck is a 1987 Hilux that never starts in the cold.",
        "I failed the harbour pilot exam once and want to retry.", "Our cat Mango only sleeps on the piano.",
        "I speak some Finnish because of my grandmother."]


@pytest.mark.parametrize("question", ["what do you know about me?", "Mit tudsz rólam?"])
def test_a_general_question_is_answered_broadly_before_any_fact_was_noted(cloud, question):
    cloud.memory._note_after = 3600  # Right after a start, nothing was read for facts yet.
    for text in LIFE:
        cloud.told(text, "How tall is a giraffe?", scope=FIRST)
    settle(cloud)
    request = ask(cloud, question)
    assert cloud.memory.facts() == []
    missing = [text for text in LIFE if text not in request]
    assert not missing, (len(missing), missing[:3])
    assert sum(len(text) for _, text in quoted_notes(request, question)) <= 12_000
    # An ordinary question still gets only what belongs to it.
    assert not [text for text in LIFE if text in ask(cloud, "Write a haiku about autumn rain.")]


def test_a_general_question_reaches_every_chat_before_more_of_one(cloud):
    cloud.memory._note_after = 3600
    cloud.told("I play the cello in a small orchestra on Thursdays.", scope=FIRST)
    cloud.told(*(f"I wrote chapter {number} of my very long novel, and " + "it went on and on " * 10 for number in range(90)),
               scope=FIRST)
    settle(cloud)
    request = ask(cloud, "what do you know about me?")
    assert "cello" in request and "chapter" in request
    assert 10_000 < sum(len(text) for _, text in quoted_notes(request, "what do you know about me?")) <= 12_000


def test_a_backlog_is_read_soon_and_a_single_new_chat_after_a_pause(cloud):
    cloud.memory._note_after = 3600
    cloud.told(*LIFE, scope=FIRST)
    settle(cloud)
    cloud.memory._pause_notes()
    assert cloud.memory._note_from - monotonic() < 3
    noted(cloud)
    cloud.told("I bought a kite.", scope=FIRST)
    settle(cloud)
    cloud.memory._pause_notes()
    assert cloud.memory._note_from - monotonic() > 3000
