"""A stand-in for Claude Code that speaks its stream protocol. What it does depends on the last line of each message."""
import json, os, sys, uuid
from pathlib import Path
from queue import Queue
from threading import Thread

base = Path(__file__).parent  # It is copied into the folder of one test.
setup = json.loads((base / "setup.json").read_text(encoding="utf-8")) if (base / "setup.json").exists() else {}


def log(value):
    with open(base / "seen.jsonl", "a", encoding="utf-8") as file:
        file.write(json.dumps(value) + "\n")


def send(value):
    sys.stdout.buffer.write(json.dumps(value).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


arguments = sys.argv[1:]
log({"started": arguments, "environment": sorted(os.environ), "folder": os.getcwd()})
if arguments[:2] == ["auth", "login"]:
    (base / "signed-in").touch()
    raise SystemExit(setup.get("login_exit", 0))
session = arguments[arguments.index("--session-id") + 1]
inbox, answers, turn = Queue(), Queue(), 0


def read():
    for line in sys.stdin.buffer:
        message = json.loads(line)
        log(message)
        (answers if message["type"] == "control_response" else inbox).put(message)
    os._exit(0)


def ask(request):
    identity = uuid.uuid4().hex
    send({"type": "control_request", "request_id": identity, "request": request})
    while True:
        reply = answers.get()
        if reply["response"]["request_id"] == identity:
            return reply["response"]["response"]


def reply_text(text):
    global turn
    turn += 1
    send({"type": "stream_event", "parent_tool_use_id": None, "event": {"type": "message_start", "message": {
        "id": f"msg_{turn}", "model": "claude-alpha-1", "usage": {"input_tokens": 3, "cache_read_input_tokens": 100, "output_tokens": 1}}}})
    send({"type": "stream_event", "parent_tool_use_id": None, "event": {"type": "content_block_delta", "index": 0,
                                                                        "delta": {"type": "text_delta", "text": text}}})
    send({"type": "stream_event", "parent_tool_use_id": None, "event": {"type": "message_delta", "usage": {"output_tokens": 9}}})


def finish(text, **changes):
    send({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": 4102444800}}}})
    send({"type": "result", "subtype": "success", "is_error": False, "result": text, "stop_reason": "end_turn",
          "modelUsage": {"claude-alpha-1": {"contextWindow": 500000}}, **changes})


def use_tool(name, given):
    call = "toolu_" + uuid.uuid4().hex
    reply_text("I will use " + name + ".")
    decision = ask({"subtype": "can_use_tool", "tool_name": name, "input": given, "tool_use_id": call})
    if decision["behavior"] != "allow":
        return "declined: " + decision["message"]
    given = decision["updatedInput"]
    if name.startswith("mcp__orsi__"):
        outcome = ask({"subtype": "mcp_message", "server_name": "orsi", "message": {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": name.removeprefix("mcp__orsi__"), "arguments": given, "_meta": {"claudecode/toolUseId": call}}}})
        return outcome["mcp_response"]["result"]["content"][0]["text"]
    if name == "Read":
        text = Path(given["file_path"]).read_text(encoding="utf-8")
    elif name == "Write":
        Path(given["file_path"]).write_text(given["content"], encoding="utf-8")
        text = "written"
    elif given.get("command") == "hang":
        while (message := inbox.get()).get("request", {}).get("subtype") != "interrupt":
            pass
        raise SystemExit
    else:
        text = "ran " + given.get("command", name)
    send({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": text}]}})
    return text


Thread(target=read, daemon=True).start()
while True:
    message = inbox.get()
    if message["type"] == "control_request":
        kind, result = message["request"]["subtype"], {}
        if kind == "initialize":
            if "orsi" in message["request"].get("sdkMcpServers", ()):
                listed = ask({"subtype": "mcp_message", "server_name": "orsi", "message": {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}})
                log({"own_tools": [tool["name"] for tool in listed["mcp_response"]["result"]["tools"]]})
            signed_in = setup.get("signed_in", True) or (base / "signed-in").exists()
            result = {"models": [
                {"value": "default", "resolvedModel": "claude-alpha-1", "displayName": "Default", "description": "Alpha 1 · Best"},
                {"value": "alpha", "resolvedModel": "claude-alpha-1", "displayName": "Alpha", "description": "Alpha 1 · Best",
                 "supportsEffort": True, "supportedEffortLevels": ["low", "high"]},
                {"value": "haiku", "resolvedModel": "claude-haiku-1", "displayName": "Haiku", "description": "Haiku 1 · Fast"}],
                "account": {"email": setup.get("email", "person@example.test"), "subscriptionType": "Claude Pro",
                            "apiProvider": setup.get("provider", "firstParty")} if signed_in else {}}
        elif kind == "get_usage":
            result = {"rate_limits": {"five_hour": {"utilization": 41.6, "resets_at": "2100-01-01T00:00:00Z"},
                                      "seven_day": {"utilization": 12, "resets_at": "2100-01-01T00:00:00Z"}}}
        send({"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"], "response": result}})
        continue
    content = message["message"]["content"]
    text = content if isinstance(content, str) else "".join(part.get("text", "") for part in content)
    send({"type": "user", "uuid": message["uuid"], "isReplay": True, "message": message["message"]})
    word, _, rest = text.strip().splitlines()[-1].partition(" ")
    if word == "tool":
        name, _, given = rest.partition(" ")
        answer = "result: " + use_tool(name, json.loads(given))
        while not inbox.empty():  # Something was added while the tool ran.
            added = inbox.get()
            send({"type": "user", "uuid": added["uuid"], "isReplay": True, "message": added["message"]})
            answer += " + " + added["message"]["content"]
        reply_text(answer)
        finish(answer)
    elif word == "fail":
        send({"type": "assistant", "error": rest, "message": {"content": [{"type": "text", "text": "private words"}]}})
        finish("private words", is_error=True)
    elif word == "die":
        os._exit(3)
    elif word == "wait":
        reply_text("Half an answer")
    elif "--json-schema" in arguments:
        finish("", structured_output={"title": "A short title"})
    else:
        reply_text("echo: " + text.strip().splitlines()[-1])
        finish("echo: " + text.strip().splitlines()[-1])
