"""Claude on the user's plan: the program, the account, replies, and tasks whose every tool O.R.S.I. decides about."""
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import sys
from threading import Timer
from time import monotonic, sleep
from uuid import uuid4

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.conversation import ConversationStore
from app.conversation.guidance import GuidanceInbox
from app.conversation.orchestrator import ConversationService
from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.inference.hybrid import HybridInferenceEngine
from app.runtime.cancellation import CancellationSource, CancellationToken
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from app.subscription import claude_account, claude_process
from app.subscription.claude_account import ClaudeAccount
from app.subscription.claude_engine import ClaudeInferenceEngine, opening_content, read_tokens, transcript_items

SYSTEM = {"role": "system", "content": "You are O.R.S.I."}


def user(text):
    return {"role": "user", "content": text}


def until(check, seconds=10):
    deadline = monotonic() + seconds
    while not check():
        assert monotonic() < deadline
        sleep(0.01)


class Program:
    def __init__(self, folder):
        self.folder, self.home, self.config = folder / "program", folder / "home", folder / "claude-config"
        self.folder.mkdir()
        shutil.copy(Path(__file__).with_name("claude_stand_in.py"), self.folder / "claude.py")

    def setup(self, **values):
        (self.folder / "setup.json").write_text(json.dumps(values), encoding="utf-8")

    def seen(self, key="started"):
        path = self.folder / "seen.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else ()
        return [value for value in map(json.loads, lines) if key in value]

    def said(self):
        return [line["message"]["content"] if isinstance(line["message"]["content"], str) else
                "".join(part.get("text", "") for part in line["message"]["content"])
                for line in self.seen("message") if line["type"] == "user"]


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Run the stand-in as if it were Claude Code, with everything else unchanged."""
    made = Program(tmp_path)
    real = claude_process.start_owned_process

    def start(command, **options):
        return real([sys.executable, "-I", "-B", str(made.folder / "claude.py"), *command[1:]], **options)
    for module in (claude_process, claude_account):
        monkeypatch.setattr(module, "start_owned_process", start)
        monkeypatch.setattr(module, "find_claude", lambda: Path(sys.executable))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(made.config))
    return made


@pytest.fixture
def engine(program):
    engine = ClaudeInferenceEngine(ClaudeAccount(program.home), owns_account=True)
    engine.account._refresh()
    yield engine
    engine.close()


# The program and the account ------------------------------------------------------------------------

def test_the_program_gets_no_key_and_asks_for_every_tool(program, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    session = claude_process.ClaudeProcess.start(program.home, tools=("Read", "Bash"), deny=("Read(//c/keys/**)",))
    session.close()
    (started,) = program.seen()
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK"} & set(started["environment"])
    arguments = started["started"]
    given = lambda name: arguments[arguments.index(name) + 1]
    settings = json.loads(given("--settings"))["permissions"]
    assert {"Read", "Bash", "PowerShell", "Write", "WebFetch"} <= set(settings["ask"]) and settings["deny"] == ["Read(//c/keys/**)"]
    assert given("--setting-sources") == "" and given("--permission-mode") == "manual" and given("--tools") == "Read,Bash"
    assert {"--no-session-persistence", "--safe-mode", "--strict-mcp-config"} <= set(arguments)


def test_the_existing_sign_in_is_found_and_no_address_is_kept(program, engine):
    account = engine.account
    assert account.signed_in and account.plan == "Pro" and account.recipient.startswith("claude:")
    assert [(model.id, model.name) for model in account.models] == [("alpha", "Alpha 1"), ("haiku", "Haiku 1")]
    assert account.default_model == "alpha" and engine.ready
    assert [(window.minutes, window.used_percent) for window in account.usage.windows] == [(300, 42), (10_080, 12)]
    assert "person@example" not in (program.home / "account_v1.json").read_text(encoding="utf-8")
    assert ClaudeAccount(program.home).signed_in  # Known again after a restart, before Claude Code runs.


@pytest.mark.parametrize("setup", ({"signed_in": False}, {"provider": "bedrock"}))
def test_only_a_plan_counts_as_signed_in(program, setup):
    program.setup(**setup)
    engine = ClaudeInferenceEngine(ClaudeAccount(program.home), owns_account=True)
    engine.account._refresh()
    assert not engine.account.signed_in and not engine.ready
    with pytest.raises(CloudInferenceError) as error:
        engine.respond([user("hello")])
    assert error.value.code == CloudErrorCode.AUTHENTICATION and not program.said()
    engine.close()


@pytest.mark.parametrize("works", (True, False))
def test_signing_in_runs_claude_codes_own_way(program, works):
    program.setup(signed_in=False, login_exit=0 if works else 1)
    account = ClaudeAccount(program.home)
    if not works:
        program.setup(signed_in=False, login_exit=1)
    assert account.sign_in() is None  # Claude Code opens the page itself.
    until(lambda: not account.signing_in and (account.signed_in or account.error))
    assert program.seen()[0]["started"] == ["auth", "login", "--claudeai"]
    assert account.signed_in is works and (works or "did not finish" in account.error)
    account.close()


def test_another_account_in_claude_code_stops_the_message(program, engine):
    program.setup(email="somebody.else@example.test")
    with pytest.raises(Exception, match="(?i)changed|recipient|account"):
        engine.respond([user("for the first account only")])
    assert not program.said()


def test_saved_tool_output_of_our_sessions_is_removed_and_nothing_else(program):
    session = claude_process.ClaudeProcess.start(program.home)
    project = program.config / "projects" / "C--work"
    ours, theirs = project / session.identity / "tool-results", project / str(uuid4())
    ours.mkdir(parents=True)
    theirs.mkdir()
    (ours / "a.txt").write_text("private")
    session.close()
    assert not ours.parent.exists() and theirs.exists() and not list((program.home / "sessions").iterdir())
    # The same after a crash, but never while the other process still runs.
    crashed, running = str(uuid4()), str(uuid4())
    for identity, owner in ((crashed, 4_000_000), (running, os.getppid())):
        (project / identity).mkdir()
        (program.home / "sessions" / identity).write_text(str(owner), encoding="ascii")
    claude_process.sweep(program.home)
    assert not (project / crashed).exists() and (project / running).exists() and theirs.exists()


# Replies and titles -----------------------------------------------------------------------------------

def test_a_reply_streams_and_reports_its_use(program, engine):
    shown = []
    engine.set_text_observer(shown.append)
    answer = engine.respond([SYSTEM, user("hello")])
    assert answer == "echo: hello" and shown[-1] == "echo: hello"
    usage = answer.completion.usage
    assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (103, 100, 9)
    assert engine.account.usage.windows[0].used_percent == 50 and engine.context_length == 500_000
    arguments = program.seen()[-1]["started"]
    assert arguments[arguments.index("--tools") + 1] == "" and not list((program.home / "sessions").iterdir())


def test_a_title_uses_the_smallest_model(program, engine):
    title = engine.project_title([SYSTEM, user("plan a picnic")], cancellation=CancellationToken())
    assert json.loads(str(title)) == {"title": "A short title"}
    arguments = program.seen()[-1]["started"]
    assert arguments[arguments.index("--model") + 1] == "haiku" and "--effort" not in arguments


@pytest.mark.parametrize("name, code", (("rate_limit", CloudErrorCode.QUOTA), ("authentication_failed", CloudErrorCode.AUTHENTICATION),
                                        ("something_new", CloudErrorCode.BAD_REQUEST)))
def test_failures_are_explained_without_repeating_the_conversation(engine, name, code):
    with pytest.raises(CloudInferenceError) as error:
        engine.respond([user("fail " + name)])
    assert error.value.code == code and "private words" not in str(error.value)


def test_credentials_never_leave_the_pc(program, engine):
    with pytest.raises(CloudInferenceError) as error:
        engine.respond([user("key: sk-proj-" + "a1B2" * 12)])
    assert error.value.code == CloudErrorCode.CREDENTIALS_IN_INPUT and not program.said()


def test_an_earlier_conversation_is_given_as_context():
    call = {"provider_call_id": "c1", "capability": "claude.read", "arguments": {"file_path": "a.txt"}}
    items = transcript_items([user("read a"), {"role": "assistant", "content": "Done."}, user("and now?")])
    (block,) = opening_content(items)
    assert block["text"].index("read a") < block["text"].index("Done.") < block["text"].index("and now?")
    assert opening_content([user("only this")]) == [{"type": "text", "text": "only this"}]
    assert call and read_tokens(None).input_tokens is None


# Tasks ------------------------------------------------------------------------------------------------

@pytest.fixture
def tasks(program, engine, tmp_path):
    """A real runtime with O.R.S.I.'s permissions and journal around the stand-in."""
    root = tmp_path / "application"
    root.mkdir()
    work = tmp_path / "work"
    (work / "keys").mkdir(parents=True)
    (work / "keys" / "x.txt").write_text("hidden")
    (work / "note.txt").write_text("The word is amber.")
    policy = replace(HostAccessPolicy.full_local(application_root=root, user_home=tmp_path, acknowledged=True),
                     protected_roots=(work / "keys",), workspace_root=work)
    inference = HybridInferenceEngine(local=None, cloud=None, claude=engine, default_mode="claude")
    config = AgentFeatureConfig(**{name: True for name in AgentFeatureConfig.model_fields if name in {
        "full_local_read_enabled", "full_local_read_acknowledged"} or re.fullmatch(
        "(filesystem_(stat|find|read_text|search|write_text|edit_text)|shell_run)_enabled", name)})
    runtime = build_agent_runtime(inference, config=config, portable_root=root, state_directory=tmp_path / "state",
                                  host_access_policy=policy)
    runtime.set_tool_approval_required(True)

    class Tasks:
        asked, decide, folder, settled, source = [], True, work, [], CancellationSource()

        def run(self, *messages, inbox=None):
            self.settled.clear()
            return runtime.run([SYSTEM, *messages], session_id="s1", turn_id="t" + uuid4().hex, portable_root=root,
                host_access_policy=policy, allowed_read_roots=(work,), cancellation=self.source.token, guidance_inbox=inbox,
                settled_observer=self.settled.append, commentary_observer=self.said.append, capability_names=runtime.registry.model_visible_names)
    made = Tasks()
    made.asked, made.settled, made.said, made.runtime, made.policy, made.inference = [], [], [], runtime, policy, inference

    def ask(record):
        made.asked.append(record)
        if made.decide is not None:
            runtime.resolve_approval(record.approval_id, made.decide)
    runtime.set_approval_requester(ask)
    yield made
    runtime.shutdown()


def tool(name, **given):
    return user(f"tool {name} {json.dumps(given)}")


def test_an_approved_write_happens_once_and_is_recorded(tasks):
    result = tasks.run(tool("Write", file_path=str(tasks.folder / "out.txt"), content="amber"))
    assert result.status == AgentRunStatus.COMPLETED and result.assistant_text == "result: written"
    (record,), (done,) = tasks.asked, tasks.settled
    assert record.capability == "claude.write" and record.approval_preview == "amber" and record.resource.endswith("out.txt")
    assert done.result.success and (tasks.folder / "out.txt").read_text() == "amber"


def test_a_declined_action_does_not_happen(tasks):
    tasks.decide = False
    result = tasks.run(tool("Write", file_path=str(tasks.folder / "out.txt"), content="amber"))
    assert result.status == AgentRunStatus.COMPLETED and "declined" in result.assistant_text
    assert not (tasks.folder / "out.txt").exists() and not tasks.settled[0].result.success


@pytest.mark.parametrize("name, given", (
    ("Read", {"file_path": "keys/x.txt"}), ("Glob", {"pattern": "../*"}), ("Task", {"prompt": "x"}),
    ("PowerShell", {"command": "x", "run_in_background": True}), ("Write", {"file_path": "note.txt"})))
def test_what_orsi_does_not_allow_never_reaches_the_user_or_the_file(tasks, name, given):
    result = tasks.run(tool(name, **given))
    assert result.status == AgentRunStatus.COMPLETED and "declined" in result.assistant_text and not tasks.asked
    assert "hidden" not in result.assistant_text


def test_a_file_with_a_key_is_not_sent(tasks):
    (tasks.folder / "note.txt").write_text("OPENAI_API_KEY=sk-proj-" + "a1B2" * 12)
    result = tasks.run(tool("Read", file_path=str(tasks.folder / "note.txt")))
    assert "sk-proj" not in (result.assistant_text or "") and not any(done.result.success for done in tasks.settled)


def test_the_process_stays_open_until_the_transcript_changes(tasks, program):
    before = len(program.seen())
    first = tasks.run(user("one"))
    tasks.run(user("one"), {"role": "assistant", "content": first.assistant_text}, user("two"))
    assert len(program.seen()) == before + 1 and program.said()[-1] == "two"
    result = tasks.run(user("changed"), {"role": "assistant", "content": first.assistant_text}, user("three"))
    assert len(program.seen()) == before + 2 and result.assistant_text == "echo: three"
    assert "changed" in program.said()[-1] and "two" not in program.said()[-1]


def test_a_stopped_command_needs_review(tasks, program):
    Timer(1, lambda: tasks.source.cancel("stop")).start()
    result = tasks.run(tool("PowerShell", command="hang"))
    assert result.status == AgentRunStatus.ACTION_OUTCOME_UNKNOWN and result.completion.tool_stop.operation == "claude.command"
    assert tasks.runtime.executor.journal.review_required and not tasks.runtime.executor.restart_required
    assert not list((program.home / "sessions").iterdir())


def test_a_stopped_answer_keeps_what_was_written(tasks):
    Timer(1, lambda: tasks.source.cancel("stop")).start()
    result = tasks.run(user("wait"))
    assert result.status == AgentRunStatus.CANCELLED and result.partial_text == "Half an answer"


def test_a_crash_is_reported_and_the_next_message_works(tasks):
    result = tasks.run(user("die"))
    assert result.status == AgentRunStatus.MODEL_UNAVAILABLE and "interrupted" in result.message
    assert tasks.run(user("again")).assistant_text == "echo: again"


def test_a_message_added_during_a_tool_arrives_in_the_same_task(tasks):
    delivered = []
    inbox = GuidanceInbox(delivered.append)
    tasks.decide = None

    def ask(record):
        inbox.add("also this")
        sleep(0.2)
        tasks.runtime.resolve_approval(record.approval_id, True)
    tasks.runtime.set_approval_requester(ask)
    result = tasks.run(tool("PowerShell", command="x"), inbox=inbox)
    assert result.status == AgentRunStatus.COMPLETED and "also this" in result.assistant_text and delivered
    # The first answer may be ready before the message arrives. Then it stays visible above the second one.
    assert "result: ran x" in result.assistant_text + "".join(item.text or "" for item in tasks.said)


def test_a_whole_chat_keeps_its_process_after_tool_work_and_remembers_it_without(tasks, program, engine, tmp_path):
    service = ConversationService(tasks.inference, ConversationStore(tmp_path / "chat.json"), agent_runtime=tasks.runtime,
        portable_root=tmp_path / "application", allowed_read_roots=tasks.policy.permission_roots(), host_access_policy=tasks.policy)
    before = len(program.seen())
    path = json.dumps({"file_path": str(tasks.folder / "note.txt")})
    assert service.run("Look:\ntool Read " + path) == "result: The word is amber."
    assert service.run("and now?") == "echo: and now?"
    assert len(program.seen()) == before + 1 and program.said()[-1] == "and now?"
    instructions = [line["request"]["appendSystemPrompt"] for line in program.seen("request")
                    if line["request"].get("appendSystemPrompt")][-1]
    assert "O.R.S.I." in instructions and "filesystem." not in instructions and "shell.run" not in instructions
    engine._forget(engine._conversations["task"])
    service.run("still there?")
    assert "claude.read finished" in program.said()[-1] and "The word is amber." in program.said()[-1]
    # Reading a chat never starts Claude Code, and a stopped message is not sent again.
    assert len(program.seen()) == before + 2
