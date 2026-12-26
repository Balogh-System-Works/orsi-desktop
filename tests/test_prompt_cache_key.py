"""One cache key per conversation. Synthetic requests only, never a provider."""
from hashlib import sha256
import json

import httpx
import openai
import pytest

from app.agent.bootstrap import build_agent_runtime
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.openai_backend import OpenAIResponsesInferenceEngine
from app.inference.prompt_cache import conversation_cache, conversation_cache_scope
from app.settings.agent import AgentFeatureConfig
from tests.test_openai_phase1 import config, response, sse_response
from tests.test_openai_replay import message
from tests.test_openai_tools import function


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    """Build views that share one scripted provider, as open threads do."""
    bodies, replies, services = [], [], []

    def handle(request):
        bodies.append(json.loads(request.content))
        number = len(bodies)
        output = replies.pop(0) if replies else [message(f"Answer {number}", f"msg_{number}")]
        if isinstance(output, Exception):
            raise output
        return sse_response(response(id=f"resp_{number}", output=output))

    monkeypatch.setattr(openai, "DefaultAsyncHttpxClient", lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handle), event_hooks=kwargs["event_hooks"]))

    def view(store, *, tools=False):
        engine = OpenAIResponsesInferenceEngine(config(max_retries=0))
        engine.set_saved_api_key("fake-never-live", "saved-1")
        runtime = build_agent_runtime(engine, config=AgentFeatureConfig(filesystem_stat_enabled=True),
            portable_root=tmp_path, state_directory=tmp_path / "runtime") if tools else None
        service = ConversationService(engine, store, agent_runtime=runtime,
            **({"portable_root": tmp_path, "allowed_read_roots": (tmp_path,)} if tools else {}))
        services.append(service)
        return service

    view.bodies, view.replies = bodies, replies
    view.store = lambda name="chat": ConversationStore(tmp_path / f"{name}.json")
    yield view
    for service in services:
        service.shutdown()


def keys(bodies):
    return [body["prompt_cache_key"] for body in bodies]


def test_later_turns_reuse_the_key_and_extend_the_cached_prefix(desktop, tmp_path):
    target = tmp_path / "probe.txt"
    target.write_text("synthetic")
    service = desktop(desktop.store(), tools=True)
    for number in (1, 2):
        desktop.replies.extend(([function(arguments={"path": str(target)}, call_id=f"call_{number}")],
                                [message("Done", f"msg_done_{number}")]))
        assert service.run(f"Inspect probe.txt, pass {number}") == "Done"
    bodies = desktop.bodies
    assert len(bodies) == 4 and len(set(keys(bodies))) == 1
    # The key only helps if the next turn really starts with the previous request.
    previous = bodies[1]["input"]
    assert bodies[2]["input"][:len(previous)] == previous
    assert bodies[2]["tools"] == bodies[1]["tools"]


def test_threads_have_separate_keys_and_never_send_their_identity(desktop):
    first, second = desktop(desktop.store("one")), desktop(desktop.store("two"))
    for service in (first, second, first, second):
        service.run("Synthetic question")
    one, two, one_again, two_again = keys(desktop.bodies)
    assert one == one_again and two == two_again and one != two
    for service, body in zip((first, second), desktop.bodies):
        identity = service.store.session_id
        assert identity not in json.dumps(body)
        assert body["prompt_cache_key"] != sha256(identity.encode()).hexdigest()


def test_key_follows_the_conversation_through_new_restore_and_reopen(desktop):
    service = desktop(desktop.store())
    service.run("First conversation")
    original = service.store.session_id
    service.new_session(preserve_history=True)
    service.run("Second conversation")
    service.restore_session(original)
    service.run("Back to the first")
    # A closed thread gets a new engine when it is opened again.
    desktop(desktop.store()).run("Reopened")
    first, second, restored, reopened = keys(desktop.bodies)
    assert first == restored == reopened != second


def test_another_credential_or_model_gets_another_key(desktop):
    engine = desktop(desktop.store()).inference

    def ask():
        with conversation_cache("same-conversation"):
            engine.respond([{"role": "user", "content": "Synthetic question"}])

    ask()
    engine.select_model("gpt-6.1-sol")
    ask()
    engine.select_model("gpt-6-luna")
    ask()
    engine.set_saved_api_key("fake-other-key", "saved-2")
    ask()
    original, model, returned, credential = keys(desktop.bodies)
    assert original == returned and len({original, model, credential}) == 3


def test_scope_ends_with_the_turn_even_after_a_failure(desktop):
    service = desktop(desktop.store())
    service.run("Works")
    desktop.replies.append(httpx.ConnectError("synthetic"))
    with pytest.raises(Exception):
        service.run("Fails")
    assert conversation_cache_scope() is None
    service.inference.respond([{"role": "user", "content": "Outside any conversation"}])
    works, failed, outside = keys(desktop.bodies)
    assert works == failed != outside
