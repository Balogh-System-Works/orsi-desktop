"""Synthetic settled receipts for completion tests. No tool runs."""
from app.agent.contracts import SettledCall
from app.capabilities.contracts import CapabilityFailure, CapabilityResult
from app.inference.protocol import ModelCapabilityCall
from app.orchestration.completion_report import completion_report

TOOLS = {"project.verify", "project.inspect", "project.assess", "shell.run"}
DELIVERED = {"image1": "1" * 64, "image2": "2" * 64}


def receipt(key, name, args, output=None, error=None):
    return SettledCall(provider_message_id=key, call=ModelCapabilityCall(provider_call_id=key,
        capability=name, arguments=args), result=CapabilityResult(call_id=key, capability=name,
        duration_ms=1, success=not error, output=output,
        error=CapabilityFailure(code=error, message="Synthetic failure") if error else None))


def edit(path="C:/app/lib/main.py", key="edit"):
    return receipt(key, "filesystem.edit_text", {"path": path}, {"path": path, "sha256": "1" * 64})


def shell(command="private command", key="shell"):
    return receipt(key, "shell.run", {"command": command}, {"command_completed": True, "output": "private output"})


def command(path="C:/app", kind="test", code=0, key="test"):
    return receipt(key, "project.verify", {"kind": kind, "project_path": path},
                   {"project_path": path, "passed": code == 0, "exit_code": code, "stop_reason": None})


def page(number, revision="a", name="forecast.xlsx", **output):
    path = "C:/app/" + name
    return receipt("page" + str(number), "project.inspect", {"kind": "document", "project_path": path},
        {"kind": "document", "project_path": path, "passed": True, "inspection_complete": True,
         "page_count": 2, "page_number": number, "artifact_sha256": revision * 64,
         "screenshot_path": f"image{number}", "screenshot_sha256": str(number) * 64,
         "spreadsheet_recalculation": "forced_on_load", **output})


def assessment(number, status="no_defect_seen"):
    return receipt("assess" + str(number), "project.assess", {},
                   {"image_id": f"image{number}", "model_assessment": status, "detail": "Readable"})


def browser(key="ui", **output):
    return receipt(key, "project.inspect", {"kind": "browser", "project_path": "C:/app",
                                            "url": "http://127.0.0.1:8000/"}, {"project_path": "C:/app", **output})


def review(request, *calls, tools=TOOLS, deliveries=DELIVERED, vision=True, current=None):
    return completion_report(request, calls, tools, deliveries, vision=vision, current=current)


def settled_calls(service):
    """Every retained tool result in turn order. The crash journal records only changes."""
    return [item for turn in service.store.turns() for item in turn.settled_calls]


def settled_tools(service):
    return [item.call.capability for item in settled_calls(service)]
