"""Threads that O.R.S.I. opens for the user. Synthetic data, scripted models, no provider."""
from contextlib import contextmanager
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from tests import test_threads as base
from tests.test_agent_runtime import ScriptedModel
from tests.test_threads import QTest, Qt, desktop, thread_groups, until
from app.agent.bootstrap import build_agent_runtime
from app.capabilities import thread_open
from app.capabilities.contracts import CapabilityArgumentError, CapabilityErrorCode, CapabilityExecutionError
from app.capabilities.thread_open import ThreadAccess, ThreadOpenArguments, ThreadOpenCapability
from app.inference.protocol import ModelCapabilityCall, ModelResponse
from app.runtime.cancellation import CancellationSource, TaskCancelled
from app.settings.agent import AgentFeatureConfig
from app.ui.threads import ThreadCoordinator


def call(name, arguments, number=1):
    return ModelResponse.calls((ModelCapabilityCall(provider_call_id=f"call-{number}", capability=name,
                                                    arguments=arguments),))


def ask(title, instructions, number=1):
    return call("thread.open", {"title": title, "instructions": instructions}, number)


@contextmanager
def scripted(tmp_path, monkeypatch, scripts, **options):
    """Give the first thread scripts[0], the next one scripts[1] and so on."""
    models = []

    def agent_for(root, number, shared):
        script = scripts[number - 1] if number <= len(scripts) else [ModelResponse.text("Done")]
        model = ScriptedModel(script)
        models.append(model)
        return build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True,
            filesystem_mkdir_enabled=True), portable_root=root, state_directory=root / "state",
            workstation_agent=shared, thread_access=ThreadAccess())

    monkeypatch.setattr(base, "agent_for", agent_for)
    with desktop(tmp_path, tools=True, **options) as owner:
        owner.window.notifications.enabled = False
        owner.window.follow_up_toggle.setChecked(False)
        yield owner, models


def submit(view, text):
    view.input.setPlainText(text)
    assert view.submit()


def results(view):
    return [item.result for turn in view.service.store.turns() for item in turn.settled_calls]


def saved(host, title):
    return next((row for row in host.root.store.thread_catalog() if row["title"] == title), None)


def test_requested_thread_works_in_the_background_and_is_unloaded(tmp_path, monkeypatch):
    folder = tmp_path / "Bread research"
    instructions = f'Create the folder "{folder}". Findings: rye needs a longer proof.'
    with scripted(tmp_path, monkeypatch, [
        [ask("Prepare bread folder", instructions), ModelResponse.text("I opened a thread for the folder.")],
        [call("filesystem.mkdir", {"path": str(folder)}), ModelResponse.text("The folder is ready.")],
    ], encrypted=True) as (owner, models):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(False)
        workspace = tmp_path
        parent._select_directory(workspace)
        submit(parent, "Research rye bread, then open a new thread that prepares a folder")
        until(lambda: folder.is_dir() and parent.thread is None and host.views == [parent])

        assert owner.window is parent and parent._root.isVisible()
        receipt = results(parent)[0]
        assert receipt.success and receipt.output["started"] is True
        row = saved(host, "Prepare bread folder")
        assert row["session_id"] == receipt.output["thread_id"] and row["status"] == "completed"
        assert row["directory"] == str(workspace)
        assert row["session_id"] in host.unread and row["session_id"] in thread_groups(host)["Active"]
        # The new thread receives its instructions only, never the parent conversation.
        seen = str(models[1].requests)
        assert "rye needs a longer proof" in seen and "Research rye bread" not in seen

        host.select(row["session_id"])
        child = owner.window
        assert child is not parent and child.service.store.session_id == row["session_id"]
        assert [m.content for m in child.service.store.visible_messages()] == [instructions, "The folder is ready."]
        assert child.service.selected_directory == workspace


def test_many_threads_open_from_one_request(tmp_path, monkeypatch):
    count = 12
    opening = [ask(f"Topic {n}", f"Summarize topic {n}", n) for n in range(count)]
    with scripted(tmp_path, monkeypatch, [[*opening, ModelResponse.text("All opened")]]) as (owner, _):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(False)
        submit(parent, f"Open {count} threads, one per topic")
        until(lambda: parent.thread is None and host.views == [parent], 90)
        assert [r.success for r in results(parent)] == [True] * count
        assert all(saved(host, f"Topic {n}")["status"] == "completed" for n in range(count))


def test_opened_thread_cannot_open_more_until_the_user_asks_there(tmp_path, monkeypatch):
    with scripted(tmp_path, monkeypatch, [
        [ask("Child", "Try to open another thread"), ModelResponse.text("Opened")],
        [ask("Grandchild", "Keep going"), ModelResponse.text("I could not open another thread")],
        [ask("Grandchild", "The user asked for this"), ModelResponse.text("Opened")],
    ]) as (owner, _):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(False)
        submit(parent, "Open a thread")
        until(lambda: parent.thread is None and host.views == [parent])
        assert saved(host, "Child") and not saved(host, "Grandchild")
        host.select(saved(host, "Child")["session_id"])
        child = owner.window
        assert results(child)[0].error.code == CapabilityErrorCode.PERMISSION_DENIED
        child.follow_up_toggle.setChecked(False)
        submit(child, "Now open that thread")
        until(lambda: child.thread is None and saved(host, "Grandchild"))
        assert results(child)[-1].success


def test_review_shows_the_instructions_and_a_denial_opens_nothing(tmp_path, monkeypatch):
    with scripted(tmp_path, monkeypatch, [
        [ask("Denied", "Prepare the folder"), ModelResponse.text("You declined")],
    ]) as (owner, models):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(True)
        submit(parent, "Open a thread")
        until(lambda: parent._approval_panel is not None)
        assert parent.runtime.pending_approval.approval_preview == "Denied\n\nPrepare the folder"
        assert len(host.views) == 1
        base.shot(owner, "thread-open-review")
        parent._approval_panel.reject()
        until(lambda: parent.thread is None)
        assert host.views == [parent] and len(models) == 1 and not saved(host, "Denied")


def test_background_review_waits_for_the_user_and_keeps_the_view(tmp_path, monkeypatch):
    folder = tmp_path / "Reviewed"
    with scripted(tmp_path, monkeypatch, [
        [ask("Needs review", "Create the folder"), ModelResponse.text("Opened")],
        [call("filesystem.mkdir", {"path": str(folder)}), ModelResponse.text("Created")],
    ]) as (owner, _):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(True)
        submit(parent, "Open a thread")
        parent._typed_at -= 10  # A review right after typing would not take the keyboard.
        until(lambda: parent._approval_panel is not None)
        until(parent._approval_panel.hasFocus, 5)
        QTest.keyClick(parent._approval_panel, Qt.Key.Key_Return)
        until(lambda: len(host.views) == 2 and host.views[1]._approval_panel is not None and parent.thread is None)
        child = host.views[1]
        assert owner.window is parent and not folder.exists()
        parent.input.setPlainText("My next message")
        host.select(child.service.store.session_id)
        base.shot(owner, "thread-open-child-review")
        assert child._approval_panel.isVisible()
        until(child._approval_panel.hasFocus, 5)
        QTest.keyClick(child._approval_panel, Qt.Key.Key_Return)
        until(lambda: child.thread is None)
        QTest.qWait(100)
        assert folder.is_dir() and child in host.views and owner.window is child
        assert parent.input.toPlainText() == "My next message"


def test_missing_recipient_leaves_a_draft_instead_of_sending(tmp_path, monkeypatch):
    with scripted(tmp_path, monkeypatch, [
        [ask("Waiting", "Prepare the folder"), ModelResponse.text("Open it and send the draft")],
    ]) as (owner, models):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(False)
        monkeypatch.setattr(host, "_same_recipient", lambda *_: False)
        submit(parent, "Open a thread")
        until(lambda: parent.thread is None)
        child = host.views[1]
        assert results(parent)[0].output["started"] is False
        assert child.input.toPlainText() == "Prepare the folder" and not models[1].requests
        assert child.service.store.session_id in thread_groups(host)["Active"]


def test_running_process_or_failure_keeps_the_view_loaded(tmp_path, monkeypatch):
    with scripted(tmp_path, monkeypatch, [
        [ask("Server", "Start the server"), ModelResponse.text("Opened")],
    ]) as (owner, _):
        host, parent = owner.threads, owner.window
        parent._set_tool_approval_required(False)
        monkeypatch.setattr(type(parent.service.agent_runtime), "holds_processes", True)
        submit(parent, "Open a thread")
        until(lambda: parent.thread is None and len(host.views) == 2 and host.views[1].thread is None)
        QTest.qWait(200)
        assert len(host.views) == 2 and not host.views[1]._closing


def test_recipient_requires_the_same_connection_and_key():
    def view(mode, endpoint="https://a.example", key=True):
        config = SimpleNamespace(base_url=endpoint, provider_name="Synthetic")
        return SimpleNamespace(service=SimpleNamespace(inference=SimpleNamespace(mode=mode,
            cloud=SimpleNamespace(config=config), cloud_has_api_key=key)))
    same = ThreadCoordinator._same_recipient
    assert same(view("cloud"), view("cloud")) and same(view("local"), view("local"))
    assert not same(view("cloud"), view("cloud", key=False))
    assert not same(view("cloud"), view("cloud", "https://b.example"))
    assert not same(view("local"), view("cloud")) and not same(view("cloud"), view("local"))


@pytest.mark.parametrize("arguments", [
    {"title": " ", "instructions": "Work"}, {"title": "Name", "instructions": "\n"},
    {"title": "Name", "instructions": " /image a cat"},
    {"title": "Name", "instructions": "Read local-path:0123456789abcdef01234567"},
    {"title": "Name", "instructions": "Work", "directory": "C:/"},
])
def test_invalid_requests_never_reach_the_desktop(arguments):
    with pytest.raises(CapabilityArgumentError):
        ThreadOpenCapability(ThreadAccess()).validate_arguments(arguments)


def test_tool_is_hidden_without_a_desktop_and_withdraws_unclaimed_requests(monkeypatch):
    access = ThreadAccess()
    tool = ThreadOpenCapability(access)
    arguments = ThreadOpenArguments(title="Name", instructions="Work")
    assert not tool.available
    seen = []
    access.opener = seen.append
    assert tool.available
    source = CancellationSource()
    context = SimpleNamespace(cancellation=source.token)
    monkeypatch.setattr(thread_open, "_ADMISSION_SECONDS", 0.1)
    with pytest.raises(CapabilityExecutionError, match="busy"):
        tool.execute(arguments, context)
    assert not seen[0].claim()
    monkeypatch.setattr(thread_open, "_ADMISSION_SECONDS", 45)
    stopped = Event()

    def run():
        try:
            tool.execute(arguments, context)
        except TaskCancelled:
            stopped.set()
    worker = Thread(target=run)
    worker.start()
    source.cancel("Stopped")
    worker.join(5)
    assert stopped.is_set() and all(not request.claim() for request in seen)


@pytest.fixture
def program(tmp_path, monkeypatch):
    from tests.test_claude_subscription import program
    return getattr(program, "__wrapped__", None)(tmp_path, monkeypatch)


@pytest.mark.parametrize("approved", (True, False))
def test_claude_opens_a_thread_that_also_runs_on_claude(tmp_path, monkeypatch, program, approved):
    import json
    from app.inference.hybrid import HybridInferenceEngine
    from app.subscription.claude_account import ClaudeAccount
    from app.subscription.claude_engine import ClaudeInferenceEngine

    account = ClaudeAccount(program.home)
    account._refresh()

    def agent_for(root, number, shared):
        model = HybridInferenceEngine(local=base.Independent(number), cloud=None, default_mode="claude" if number == 1 else "local",
                                      claude=ClaudeInferenceEngine(account))
        return build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True), portable_root=root,
            state_directory=root / "state", workstation_agent=shared, thread_access=ThreadAccess())
    monkeypatch.setattr(base, "agent_for", agent_for)
    with desktop(tmp_path, tools=True) as owner:
        host, parent = owner.threads, owner.window
        parent.notifications.enabled = False
        parent.follow_up_toggle.setChecked(False)
        parent._set_tool_approval_required(not approved)
        submit(parent, "tool mcp__orsi__thread_open " + json.dumps({"title": "Bread", "instructions": "Look into rye"}))
        if not approved:
            until(lambda: parent.runtime.pending_approval is not None)
            parent.service.resolve_approval(parent.runtime.pending_approval.approval_id, False)
        until(lambda: parent.thread is None and host.views == [parent])
        assert results(parent)[0].success is approved
        assert bool(saved(host, "Bread")) is approved
        if approved:
            assert saved(host, "Bread")["status"] == "completed" and program.said()[-1] == "Look into rye"
            assert host.left and host.root.store.thread_catalog()
