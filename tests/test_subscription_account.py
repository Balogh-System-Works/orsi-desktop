"""The Codex process, its settings and the account, against a stand-in program on this PC."""
import json
import os
from pathlib import Path
import sys
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from app.inference.cloud_errors import CloudErrorCode, CloudInferenceError
from app.state.storage import JsonStore
from app.subscription import codex_install, codex_server
from app.subscription.codex_account import CodexAccount, SubscriptionCatalog, read_models, read_usage
from app.subscription.codex_server import CLOSED, VIOLATION, CodexServer

PROGRAM = '''
import json, os, sys
home = os.environ["CODEX_HOME"]
def log(value):
    with open(os.path.join(home, "seen.jsonl"), "a", encoding="utf-8") as file: file.write(json.dumps(value) + "\\n")
if sys.argv[1:3] == ["debug", "models"]:
    print(json.dumps({"models": [{"slug": "gpt-6-luna", "context_window": 1000, "max_context_window": 4000, "tool_mode": "code_mode_only"}]}))
    raise SystemExit
log({"arguments": sys.argv[1:], "environment": sorted(os.environ)})
state = {"signed_in": os.path.exists(os.path.join(home, "signed-in"))}
def send(value): sys.stdout.write(json.dumps(value) + "\\n"); sys.stdout.flush()
for line in sys.stdin:
    message = json.loads(line); method, identity = message.get("method"), message.get("id"); log(message)
    if method is None or identity is None: continue
    result = {}
    if method == "initialize": result = {"userAgent": "orsi_desktop/VERSION (Windows)"}
    elif method == "account/read":
        result = {"account": {"type": "KIND", "email": "person@example.test", "planType": "plus"} if state["signed_in"] else None, "userId": "user-1"}
    elif method == "model/list":
        result = {"data": [{"model": "gpt-6-luna", "displayName": "GPT-6-Luna", "isDefault": True, "defaultReasoningEffort": "medium",
                  "supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "ultra")], "inputModalities": ["text", "image"]}]}
    elif method == "account/rateLimits/read":
        result = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 41.6, "windowDurationMins": 300, "resetsAt": 1900000000}, "secondary": None}}
    elif method == "thread/start":
        result = {"thread": {"id": "t1"}, "modelProvider": "openai", "instructionSources": SOURCES}
    elif method == "account/login/start":
        result = {"loginId": "login-1", "authUrl": "https://auth.openai.com/authorize?x=1"}
    elif method == "account/logout": state["signed_in"] = False
    elif method == "refuse": send({"id": identity, "error": {"code": -32000, "message": "private words"}}); continue
    elif method == "die": raise SystemExit(3)
    elif method == "ask": send({"id": "s1", "method": "item/commandExecution/requestApproval", "params": {"threadId": "t1"}})
    elif method == "finish-login":
        open(os.path.join(home, "signed-in"), "w").close(); state["signed_in"] = True
        send({"id": identity, "result": {}})
        send({"method": "account/login/completed", "params": {"loginId": "login-1", "success": True}}); continue
    elif method == "wait": continue
    send({"id": identity, "result": result})
'''


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Run the stand-in as if it were Codex, with everything else unchanged."""
    def install(version="0.178.0", kind="chatgpt", sources="[]"):
        script = tmp_path / "codex.py"
        script.write_text(PROGRAM.replace("VERSION", version).replace("KIND", kind).replace("SOURCES", sources), encoding="utf-8")
        real = codex_server.start_owned_process
        monkeypatch.setattr(codex_server, "start_owned_process",
                            lambda command, **options: real([sys.executable, "-I", "-B", str(script), *command[1:]], **options))
        monkeypatch.setattr(codex_server, "find_codex", lambda: Path(sys.executable))
        return tmp_path / "home"
    return install


def seen(home):
    return [json.loads(line) for line in (home / "seen.jsonl").read_text(encoding="utf-8").splitlines()]


def until(check, seconds=10):
    end = monotonic() + seconds
    while not check():
        assert monotonic() < end
        sleep(0.02)


def test_codex_starts_without_its_own_tools_keys_or_personal_settings(program, monkeypatch):
    home = program()
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "synthetic")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test")
    server = CodexServer.start(home)
    try:
        started = seen(home)[0]
        assert not {"OPENAI_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"} & set(started["environment"])
        arguments = started["arguments"]
        for setting in ("features.shell_tool=false", "features.plugins=false", 'web_search="disabled"', "notify=[]",
                        'forced_login_method="chatgpt"', "project_doc_max_bytes=0", 'history.persistence="none"'):
            assert setting in arguments
        model = json.loads((home / "models.json").read_text(encoding="utf-8"))["models"][0]
        assert model["tool_mode"] == "direct" and model["shell_type"] == "disabled" and model["context_window"] == 4000
        assert server.limits == {"gpt-6-luna": 1000}
        assert server.open_thread(model="gpt-6-luna") == "t1"
        opened = seen(home)[-1]["params"]
        assert opened["ephemeral"] and opened["environments"] == [] and opened["sandbox"] == "read-only"
    finally:
        server.close()
    assert not server.alive


def test_personal_codex_instructions_are_refused(program):
    server = CodexServer.start(program(sources='["C:/someone/AGENTS.md"]'))
    try:
        with pytest.raises(CloudInferenceError, match="do not belong to O.R.S.I."):
            server.open_thread(model="gpt-6-luna")
    finally:
        server.close()


def test_an_old_version_is_refused(program):
    with pytest.raises(CloudInferenceError, match="too old"):
        CodexServer.start(program(version="0.140.2"))


def test_requests_of_codex_itself_are_declined_and_reported(program):
    home = program()
    server = CodexServer.start(home)
    try:
        events = server.events("t1")
        server.request("ask")
        assert events.get(timeout=5)["method"] == VIOLATION
        until(lambda: any(message.get("id") == "s1" and "error" in message for message in seen(home)))
        with pytest.raises(CloudInferenceError) as caught:
            server.request("refuse")
        assert "private" not in str(caught.value)
    finally:
        server.close()


def test_a_crash_releases_everyone_who_waits(program):
    server = CodexServer.start(program())
    failures, done = [], Event()
    def wait():
        try:
            server.request("wait", timeout=30)
        except CloudInferenceError as error:
            failures.append(error)
        done.set()
    try:
        events = server.events("t1")
        Thread(target=wait, daemon=True).start()
        sleep(0.1)
        with pytest.raises(CloudInferenceError):
            server.request("die")
        assert done.wait(5) and failures[0].retryable
        assert events.get(timeout=5)["method"] == CLOSED and not server.alive
    finally:
        server.close()


def test_sign_in_restarts_codex_and_keeps_no_address_or_name(program):
    home = program()
    account = CodexAccount(home)
    try:
        assert not account.signed_in
        with pytest.raises(CloudInferenceError, match="Sign in"):
            account.ready_server()
        signed_out = account.recipient
        assert account.sign_in().startswith("https://auth.openai.com/") and account.signing_in
        account._server.request("finish-login")
        until(lambda: account.signed_in and account.usage is not None)
        assert not account.signing_in and account.plan == "plus" and account.recipient != signed_out
        assert [(model.id, model.name, model.supported_reasoning_efforts, model.reasoning_effort) for model in account.models] == [
            ("gpt-6-luna", "GPT-6 Luna", ("low", "medium"), "medium")]
        assert account.models[0].max_input_tokens == 1024 and account.usage.windows[0].used_percent == 42
        saved = (home / "account_v1.json").read_text(encoding="utf-8")
        assert "person" not in saved and "user-1" not in saved
        again = CodexAccount(home)  # The next launch knows the models before Codex runs.
        assert again.recipient == account.recipient and again.models == account.models
        account.sign_out()
        assert not account.signed_in and account.revision == 2
    finally:
        account.close()
    with pytest.raises(CloudInferenceError):
        account.server()


def test_an_api_key_login_is_never_used(program):
    home = program(kind="apiKey")
    home.mkdir()
    (home / "signed-in").touch()
    account = CodexAccount(home)
    try:
        with pytest.raises(CloudInferenceError) as caught:
            account.ready_server()
        assert caught.value.code == CloudErrorCode.AUTHENTICATION
    finally:
        account.close()


def test_restricted_local_never_starts_codex(program, monkeypatch):
    home = program()
    monkeypatch.setenv("ORSI_RESTRICTED_LOCAL", "1")
    with pytest.raises(CloudInferenceError, match="Restricted Local"):
        CodexAccount(home).server()
    assert not (home / "seen.jsonl").exists()


def test_the_search_for_codex_ignores_relative_folders(tmp_path, monkeypatch):
    (tmp_path / "codex.exe").touch()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(CloudInferenceError, match="not installed"):
        codex_install.find_codex({"PATH": os.pathsep.join((".", "", "tools"))})
    assert codex_install.find_codex({"PATH": str(tmp_path)}).name == "codex.exe"


def test_choices_are_remembered_for_each_model(tmp_path):
    entries = [{"model": name, "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
                "defaultReasoningEffort": "low", "isDefault": name == "b"} for name in ("a", "b")]
    models, default = read_models([*entries, {"model": "c", "hidden": True}, {"model": "../d"}], {"a": 200_000})
    account = type("Account", (), {"models": models, "default_model": default})()
    catalog = SubscriptionCatalog(account, JsonStore(tmp_path / "selection.json"))
    assert catalog.current_id == "b" and catalog.profiles[0].max_input_tokens == 190_000
    catalog.select("a")
    catalog.select_reasoning_effort("high")
    catalog.select("b")
    again = catalog.reopened()
    assert again.current_id == "b" and again.current_profile.reasoning_effort == "low"
    again.select("a")
    assert again.current_profile.reasoning_effort == "high"
    with pytest.raises(ValueError):
        again.select("c")


def test_usage_reads_only_known_values():
    usage = read_usage({"primary": {"usedPercent": 130, "windowDurationMins": 300, "resetsAt": 5}, "secondary": {"usedPercent": "x"},
                        "rateLimitReachedType": "primary"})
    assert usage.reached and [(window.minutes, window.used_percent, window.resets_at) for window in usage.windows] == [(300, 100, 5)]


@pytest.mark.parametrize("answers", [True, False])
def test_deleting_a_profile_ends_its_own_sign_in_and_no_other(tmp_path, monkeypatch, answers):
    from app.settings import paths
    from app.vault.profiles import ProfileManager
    monkeypatch.setattr(paths, "PATHS", type("Paths", (), {"state": tmp_path / "state"}))
    monkeypatch.setattr(codex_install, "find_codex", lambda: Path(sys.executable))
    commands = []

    def run(command, **options):
        commands.append((command[1:], options["env"]["CODEX_HOME"]))
        if not answers:
            raise OSError("private words")
        return b""
    monkeypatch.setattr(codex_server, "run_codex", run)
    manager = ProfileManager(tmp_path / "application")
    manager.create(tmp_path / "profile", mode="local", encrypted=False)
    mine = codex_install.home_of(manager.session._vault.root)  # As the app names it at startup.
    other, none = codex_install.home_of(tmp_path / "other"), codex_install.home_of(None)
    assert len({mine, other, none}) == 3
    for home in (mine, other, none):
        codex_install.prepare_home(home)
        (home / "auth.json").write_text("synthetic")
    manager.delete_current(consent=True)
    assert commands == [(["logout"], str(mine))]
    assert not mine.exists() and (other / "auth.json").exists() and (none / "auth.json").exists()


def test_a_start_removes_what_a_crash_left_and_blocks_the_log(program):
    home = program()
    codex_install.prepare_home(home)
    (home / "orsi-speech-abc").mkdir()
    (home / "orsi-speech-abc/recording.wav").write_bytes(b"synthetic")
    (home / "generated_images/t1").mkdir(parents=True)
    (home / "generated_images/t1/image.png").write_bytes(b"synthetic")
    (home / "logs_2.sqlite").write_bytes(b"synthetic")
    (home / "auth.json").write_text("synthetic")
    server = CodexServer.start(home)
    try:
        arguments = seen(home)[0]["arguments"]
    finally:
        server.close()
    log_folder = codex_install.no_logs(home)
    assert "log_dir=" + json.dumps(str(log_folder)) in arguments and log_folder.is_file()  # So no log can be made in it.
    assert not any((home / name).exists() for name in ("orsi-speech-abc", "generated_images", "logs_2.sqlite"))
    assert (home / "auth.json").exists() and (home / "config.toml").exists()
