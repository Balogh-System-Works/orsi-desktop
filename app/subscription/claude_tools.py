"""Claude Code's own tools as O.R.S.I. capabilities.

Claude Code runs them, but only after O.R.S.I. has checked the exact request, asked
where her rules say so, and recorded it. They exist for one run and only for Claude.
"""
from __future__ import annotations

from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path, PureWindowsPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.capabilities.contracts import (
    Capability, CapabilityErrorCode as Code, CapabilityExecutionError as Error, ExecutionIsolation, PermissionClass)
from app.capabilities.registry import CapabilityLookupError, CapabilityRegistration
from app.capabilities.web import WebError, public_read_url
from app.inference.cloud_errors import CloudInferenceError
from app.runtime.cancellation import TaskCancelled
from app.security.permissions import PermissionGate, PermissionRule
from app.subscription.claude_process import deny_rule

_MAX_CHECKED_BYTES = 16 * 1024 * 1024
_MAX_KEPT_TEXT = 40_000
_MAX_REVIEW = 60_000
_MISMATCH = "This request changed after it was checked."


def _reviewable(text):
    if len(text) > _MAX_REVIEW:
        raise Error(Code.INVALID_ARGUMENTS, "This is too long to review at once. Do it in smaller steps.")
    return text


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    # Claude Code's other settings of a tool. They stay part of the request that is checked and recorded.
    options: dict[str, Any] = Field(default_factory=dict)


class _ReadArguments(_Arguments):
    file_path: str = Field(min_length=1, max_length=32767)


class _GlobArguments(_Arguments):
    pattern: str = Field(min_length=1, max_length=4096)
    path: str | None = Field(default=None, max_length=32767)


class _GrepArguments(_GlobArguments):
    pattern: str = Field(min_length=1, max_length=65536)


class _WriteArguments(_ReadArguments):
    content: str


class _EditArguments(_ReadArguments):
    old_string: str
    new_string: str


class _CommandArguments(_Arguments):
    command: str = Field(min_length=1, max_length=65536)
    run_in_background: bool | None = None


class _SearchArguments(_Arguments):
    query: str = Field(min_length=1, max_length=4000)


class _FetchArguments(_Arguments):
    url: str = Field(min_length=1, max_length=4096)


def tool_arguments(kind, given):
    """Claude Code's input in the form of O.R.S.I.'s arguments, with nothing left out."""
    known = kind.arguments_model.model_fields.keys() - {"options"}
    given = {key: value for key, value in given.items() if value is not None}
    return {**{key: value for key, value in given.items() if key in known},
            "options": {key: value for key, value in given.items() if key not in known}}


class ClaudeTool(Capability):
    """One of Claude Code's tools. `execute` lets it run and waits for its result."""
    execution_isolation = ExecutionIsolation.IN_PROCESS_COOPERATIVE
    timeout_seconds = 120.0
    description = "Runs in Claude Code after O.R.S.I. has checked it."
    failure_is_output = False

    def __init__(self, run, *, write_policy=None):
        self.run, self.write_policy = run, write_policy

    def _path(self, value):
        """Claude Code reads a relative path from its working folder, so the check does too."""
        return value if PureWindowsPath(value).is_absolute() else str(Path(self.run.folder) / value)

    def _readable(self, value, context):
        if context.host_access_policy is None:
            raise Error(Code.PERMISSION_DENIED, "File access is unavailable.")
        return context.host_access_policy.resolve_read(self._path(value)).resolved

    def before(self, arguments, context):
        """A last check right before Claude Code goes ahead."""

    def execute(self, arguments, context):
        event = self.run.event(context.call_id)
        asked = tool_arguments(type(self), event["request"]["input"])
        resource = self.permission_resource(arguments, context)
        if (arguments.model_dump(mode="json", exclude_none=True) != asked
                or context.authorized_resource != (str(resource) if resource is not None else None)):
            raise Error(Code.PERMISSION_DENIED, _MISMATCH)
        self.before(arguments, context)
        context.cancellation.raise_if_cancelled()
        session = self.run.session
        try:
            answer = session.result_of(event["request"]["tool_use_id"])
            self.run.allowed.add(context.call_id)
            session.allow(event)
            while True:
                if context.cancellation.is_cancelled:
                    session.interrupt()
                    raise TaskCancelled("The task was stopped.")
                try:
                    text, failed = answer.result(timeout=0.05)
                    break
                except FutureTimeout:
                    continue
        except CloudInferenceError:
            code = Code.INTERNAL_ERROR if self.permission is PermissionClass.READ else Code.OUTCOME_UNKNOWN
            raise Error(code, "Claude Code stopped before it reported a result.") from None
        if failed and not self.failure_is_output:
            raise Error(Code.INTERNAL_ERROR, (text.strip() or "Claude Code could not do this.")[:500])
        result = {"text": text[:_MAX_KEPT_TEXT], **({"shortened": True} if len(text) > _MAX_KEPT_TEXT else {})}
        return {**result, "failed": failed} if self.failure_is_output else result


class ClaudeRead(ClaudeTool):
    name, arguments_model, permission = "claude.read", _ReadArguments, PermissionClass.READ

    def permission_resource(self, arguments, context):
        return self._readable(arguments.file_path, context)

    def before(self, arguments, context):
        path = self.permission_resource(arguments, context)
        if context.check_cloud_source is None or not path.is_file():
            return
        try:
            if path.stat().st_size > _MAX_CHECKED_BYTES:
                raise Error(Code.OUTPUT_LIMITED, "This file is too large to check before it is sent. Read a smaller copy.")
            context.check_cloud_source(path.read_bytes().decode("utf-8", errors="ignore"))
        except OSError:
            raise Error(Code.INACCESSIBLE, "The file could not be read.") from None


class ClaudeGlob(ClaudeTool):
    name, arguments_model, permission = "claude.glob", _GlobArguments, PermissionClass.READ

    def permission_resource(self, arguments, context):
        # The pattern itself could lead out of the folder that is checked here.
        if PureWindowsPath(arguments.pattern).anchor or ".." in PureWindowsPath(arguments.pattern).parts:
            raise Error(Code.INVALID_ARGUMENTS, "Give the folder as path and use a pattern below it.")
        return self._readable(arguments.path or str(self.run.folder), context)


class ClaudeGrep(ClaudeTool):
    name, arguments_model, permission = "claude.grep", _GrepArguments, PermissionClass.READ

    def permission_resource(self, arguments, context):
        return self._readable(arguments.path or str(self.run.folder), context)


class ClaudeWrite(ClaudeTool):
    name, arguments_model, permission = "claude.write", _WriteArguments, PermissionClass.WRITE

    def permission_resource(self, arguments, context):
        return self.write_policy.resolve_text_file(self._path(arguments.file_path))

    def approval_preview(self, arguments, context):
        return _reviewable(arguments.content)


class ClaudeEdit(ClaudeWrite):
    name, arguments_model = "claude.edit", _EditArguments

    def approval_preview(self, arguments, context):
        lines = ["- " + line for line in arguments.old_string.splitlines()]
        lines += ["+ " + line for line in arguments.new_string.splitlines()]
        if arguments.options.get("replace_all") is True:
            lines.insert(0, "Every match in this file:")
        return _reviewable("\n".join(lines))


class ClaudeCommand(ClaudeTool):
    name, arguments_model, permission = "claude.command", _CommandArguments, PermissionClass.EXECUTE
    requires_exact_approval = True
    timeout_seconds = 900.0
    failure_is_output = True

    def permission_resource(self, arguments, context):
        if arguments.run_in_background:
            raise Error(Code.INVALID_ARGUMENTS, "Background commands are not available here. Run it in the foreground.")
        return self._readable(str(self.run.folder), context)

    def approval_preview(self, arguments, context):
        shell = self.run.event(context.call_id)["request"]["tool_name"]
        return _reviewable(f"{shell}, starting in {self.run.folder}\n"
            "It has your account's file and network access. The folder is not a sandbox.\n\n" + arguments.command
            + "".join(f"\n{key}: {value}" for key, value in arguments.options.items() if key != "description"))


class ClaudeWebSearch(ClaudeTool):
    name, arguments_model, permission = "claude.web_search", _SearchArguments, PermissionClass.READ
    requires_exact_approval = True

    def _outgoing(self, value, context):
        if context.check_cloud_source is not None:
            context.check_cloud_source(value)
        return value

    def approval_preview(self, arguments, context):
        return self._outgoing(arguments.query + "".join(
            f"\n{key}: {value}" for key, value in arguments.options.items()), context)


class ClaudeWebFetch(ClaudeWebSearch):
    name, arguments_model = "claude.web_fetch", _FetchArguments

    def approval_preview(self, arguments, context):
        try:
            public_read_url(arguments.url)  # The same places as O.R.S.I.'s own reader, so nothing on this PC or network.
        except WebError:
            raise Error(Code.INVALID_ARGUMENTS, "Use a public HTTPS address.") from None
        return self._outgoing(arguments.url, context)


# Claude Code's name, our capability, and the O.R.S.I. tool whose switch and permission rules it follows.
TOOLS = (
    ("Read", ClaudeRead, "filesystem.read_text"),
    ("Glob", ClaudeGlob, "filesystem.find"),
    ("Grep", ClaudeGrep, "filesystem.search"),
    ("Write", ClaudeWrite, "filesystem.write_text"),
    ("Edit", ClaudeEdit, "filesystem.edit_text"),
    ("Bash", ClaudeCommand, "shell.run"),
    ("PowerShell", ClaudeCommand, "shell.run"),
    ("WebSearch", ClaudeWebSearch, "web.search"),
    ("WebFetch", ClaudeWebFetch, "web.read"),
)
# O.R.S.I.'s own tools that Claude Code has nothing like.
OWN_NAMES = frozenset({"thread.open", "conversation.read_turn", "skill.read_reference", "application.launch"})
OWN_NAMESPACES = ("private.", "deploy.")


def offers_to_claude(name):
    return name in OWN_NAMES or name.startswith(OWN_NAMESPACES)


def scoped_tools(registry, gate, run, allowed_names):
    """This run's catalog and rules, and which of Claude Code's tools are switched on."""
    registrations, rules, names, added = [], list(gate.rules), {}, set()
    for claude_name, kind, equivalent in TOOLS:
        try:
            original = registry.resolve(equivalent)
        except CapabilityLookupError:
            continue
        if not original.available or allowed_names is not None and equivalent not in allowed_names:
            continue
        names[claude_name] = kind
        if kind.name in added:
            continue
        added.add(kind.name)
        registrations.append(CapabilityRegistration(
            kind(run, write_policy=getattr(original, "policy", None)), enabled=True, model_visible=True))
        rules += [PermissionRule(f"{kind.name.replace('.', '-').replace('_', '-')}-{rule.rule_id}"[:128], rule.decision,
                                 permission=rule.permission, capability_pattern=kind.name, resource_root=rule.resource_root)
                  for rule in gate.rules if rule.capability_pattern == equivalent]
    return registry.extended(registrations), PermissionGate(rules), names


def denied_folders(policy, home):
    """What Claude Code must not even find by searching: O.R.S.I.'s own files and the usual places for keys."""
    from app.security.credential_data import _PRIVATE_DIRECTORIES
    roots = [*(policy.protected_roots if policy is not None else ()), home]
    if policy is not None:
        roots += [policy.user_home / name for name in sorted(_PRIVATE_DIRECTORIES) if name != ".git"]
    return tuple(deny_rule(root) for root in roots)
