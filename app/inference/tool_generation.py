"""Request-local smaller operations after an interrupted cloud tool proposal."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import json

_LEVEL = ContextVar("orsi_tool_generation_recovery", default=0)
_KEEP_REJECTIONS = ContextVar("orsi_keep_argument_rejections", default=False)
_TEXT_FIELDS = {"filesystem.write_text": ("text",), "filesystem.edit_text": ("old_text", "new_text"),
                "private.write": ("text",), "private.edit": ("old_text", "new_text"),
                "shell.run": ("command",)}


def recovery_level():
    return _LEVEL.get()


def keeps_argument_rejections():
    return _KEEP_REJECTIONS.get()


def text_limit(level):
    return 1024 if level == 1 else 512


def argument_limit(level):
    return 4096 if level == 1 else 2048


@contextmanager
def recovering_tool_generation(level, *, keep_argument_rejections=False):
    if type(level) is not int or level not in {0, 1, 2}:
        raise ValueError("Invalid generation recovery level.")
    token = _LEVEL.set(level)
    rejection_token = _KEEP_REJECTIONS.set(keep_argument_rejections)
    try:
        yield
    finally:
        _KEEP_REJECTIONS.reset(rejection_token)
        _LEVEL.reset(token)


def bounded_definitions(definitions, level):
    if not level:
        return tuple(definitions)
    values = []
    for definition in definitions:
        fields = _TEXT_FIELDS.get(definition.name, ())
        schema = deepcopy(definition.input_schema)
        for field in fields:
            item = schema.get("properties", {}).get(field)
            # A command is nullable because status/list/stop need no script.
            if isinstance(item, dict):
                for branch in item.get("anyOf", [item]):
                    if branch.get("type") == "string":
                        branch["maxLength"] = min(branch.get("maxLength", text_limit(level)), text_limit(level))
        values.append(definition.model_copy(update={"input_schema": schema}))
    return tuple(values)


def recovery_violation(calls, level):
    """Distinguish oversized arguments from a batch of individually small calls."""
    from app.inference.protocol import ModelProtocolFailure, ModelProtocolFailureCode

    if not level:
        return None
    for call in calls:
        fields = _TEXT_FIELDS.get(call.capability, ())
        values = (call.arguments.get(field) for field in fields)
        too_long = any(isinstance(value, str) and len(value) > text_limit(level) for value in values)
        if too_long or len(json.dumps(call.arguments, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > argument_limit(level):
            return ModelProtocolFailure(code=ModelProtocolFailureCode.RECOVERY_BOUNDS_EXCEEDED,
                capability=call.capability, message="One operation exceeded the recovery size limit.")
    if len(calls) != 1:
        return ModelProtocolFailure(code=ModelProtocolFailureCode.RECOVERY_BOUNDS_EXCEEDED,
            message="Recovery requires a single operation.")
    return None


def bounded_calls_fit(calls, level):
    return recovery_violation(calls, level) is None


def recovery_feedback(level):
    return {"role": "system", "content": (
        "Generation recovery now requires one smaller complete operation per response, with at most "
        f"{argument_limit(level)} UTF-8 bytes of JSON arguments. File text, old_text, new_text and shell commands "
        f"each have a {text_limit(level)}-character limit. Use small exact edits and unique short anchors. "
        "Keep commands short. Write scripts in small stages with file tools before running them. "
        "Create new files in small complete stages, then extend them with exact edits. Read files as needed. "
        "Never shorten existing files or insert placeholders to fit the limit. Keep the original task scope, "
        "wait for every tool result, and continue until the requested work is complete or concretely blocked. "
        "All prior incomplete proposals were discarded and never executed; do not repeat settled changes."
    )}
