"""Decide whether a proposed terminal answer has current, scoped check receipts.

Never parse assistant prose for exceptions. Only the current request can waive
checks. Shell output is neither an instruction nor evidence of inspection.
"""
from dataclasses import dataclass
from pathlib import PureWindowsPath
import re

from app.agent.goals import TaskGoal, replay_goal
from app.agent.progress import _target_name
from app.agent.source_evidence import shell_may_mutate
from app.agent.verification_summary import inspection_records
from app.capabilities.contracts import CapabilityErrorCode as Code


_DOCUMENTS = {
    ".xlsx": r"\b(?:xlsx|workbooks?|spreadsheets?|excel files?)\b",
    ".pdf": r"\bpdfs?\b",
    ".docx": r"\b(?:docx|word documents?)\b",
    ".pptx": r"\b(?:pptx|powerpoint|slide decks?|presentations?)\b",
}
_CODE = frozenset(".py .pyw .js .mjs .cjs .ts .jsx .tsx .vue .svelte .rs .go .java .kt .cs .c .cpp .h .hpp .rb .php .swift .ps1 .sh .sql .dart .lua".split())
_UI = frozenset(".html .htm .css .scss .jsx .tsx .vue .svelte".split())
_BLOCKED = {Code.PERMISSION_DENIED, Code.INACCESSIBLE, Code.EXECUTOR_UNAVAILABLE,
            Code.DISABLED_CAPABILITY, Code.ISOLATION_REQUIRED}
_SKIP = re.compile(
    r"(?:^|[.!?,;\n]\s*|\band\s+|(?=\bwithout\b))(?:please\s+)?(?:skip|omit|do not|don't|no|without)"
    r"\s+(?:(?:run|running|perform|do|use|the|any|all)\s+)*"
    r"(?P<scope>browser|visual|layout|screenshots?|ui|document|build|tests?|unit tests?|verification|checks?|verify|inspect)"
    r"(?:\s+(?:checks?|verification|tests?|inspection|review|needed|required|this time|it yet))*"
    r"(?=\s*(?:$|[.!?,;\n]|and\b))")
_ACTION = re.compile(r"\b(?:make|create|generate|produce|build|write|save|export|edit|update|change|fix|revise|deliver|render|inspect|verify|check|review|validate|convert|prepare|design)\b")
_INFORMATION = re.compile(r"^(?:why|what|when|where|how (?:can|could|would|do|did|to)|explain|describe)\b")
_SHELL_SAVE = re.compile(
    r"""(?:\.(?:save|saveas|to_excel|write_bytes)\s*\(\s*|(?:out-file|set-content|>|-outFile)\s+)(?:r|f)?["']([^"'\r\n]+)["']""",
    re.IGNORECASE)
_REQUEST_FILE = re.compile(
    r"""["'`]([^"'`\r\n]+\.(?:docx|xlsx|pptx|pdf))["'`]|(?<![\w./\\-])((?:[a-z]:[\\/])?[\w./\\-]+\.(?:docx|xlsx|pptx|pdf))\b""")


@dataclass(frozen=True)
class Requirement:
    kind: str
    target: PureWindowsPath | None = None
    suffix: str = ""

    def matches(self, check):
        if self.kind == "code":
            if check.kind not in {"build", "test"}:
                return False
        elif self.kind == "ui":
            if check.kind not in {"browser", "desktop"}:
                return False
        elif check.kind != self.kind:
            return False
        root = PureWindowsPath(check.project_path)
        if self.kind == "document":
            if self.target:
                if self.target.is_absolute():
                    return root == self.target
                return PureWindowsPath(*root.parts[-len(self.target.parts):]) == self.target
            return root.suffix.lower() == self.suffix
        return not self.target or root in self.target.parents


def _requirements(request, calls):
    # Quoted and fenced examples cannot grant exceptions.
    text = request.casefold().replace("’", "'").strip()
    text = re.sub(r"```.*?(?:```|$)", " ", text, flags=re.DOTALL)
    text = re.sub(r"(?m)^[ \t]*>.*$", "", text)
    instructions = re.sub(r'"[^"\n]*"|`[^`\n]*`', " ", text)
    skips = {match["scope"] for match in _SKIP.finditer(instructions)}
    if skips & {"verification", "verify", "checks", "check"}:
        return set()
    scope = _SKIP.sub(" ", text)
    if _INFORMATION.search(scope) and not re.search(r"[.!?\n]\s*(?:please\s+)?"+_ACTION.pattern, scope):
        scope = ""
    needs = set()
    if _ACTION.search(scope):
        named = [PureWindowsPath(quoted or bare) for quoted, bare in _REQUEST_FILE.findall(scope)]
        for suffix, pattern in _DOCUMENTS.items():
            if re.search(pattern, scope):
                names = [path for path in named if path.suffix == suffix]
                if names:
                    needs.update(Requirement("document", path) for path in names)
                else:
                    needs.add(Requirement("document", suffix=suffix))
    if re.search(r"\b(?:run|execute) (?:[\w-]+ ){0,4}(?:tests?|pytest|unittest)\b|^test (?:the |this )?(?:project|code|app)\b", scope):
        needs.add(Requirement("test"))
    if re.search(r"\b(?:run (?:the )?build|build (?:the |this )?(?:project|solution|package))\b", scope):
        needs.add(Requirement("build"))
    if re.search(r"\b(?:check|inspect|test|verify|build|create|fix|update|make) (?:[\w-]+ ){0,3}"
                 r"(?:browser|preview|ui|website|web page|web app|desktop app|landing page)\b", scope):
        needs.add(Requirement("ui"))
    if re.search(r"\b(?:check|inspect|review|verify) (?:this |the )?page visually\b", scope):
        needs.add(Requirement("ui"))

    # Structured writes give exact targets, including multiple projects.
    changed = set()
    shell_code = _ACTION.search(scope) and re.search(r"\b(?:code|script|function|bug|module|backend|api)\b", scope)
    for item in calls:
        if not item.result.success:
            continue
        name, output = item.call.capability, item.result.output or {}
        if name == "shell.run" and output.get("command_completed"):
            # A literal save target can add work, never waive it. Do not infer
            # writes from directory listings or execute anything discovered.
            command = item.call.arguments.get("command") or ""
            for value in _SHELL_SAVE.findall(command) if output.get("command_succeeded") is not False else ():
                target = PureWindowsPath(value)
                if "$" not in value and "{" not in value and target.suffix.lower() in (*_DOCUMENTS, *_UI, *_CODE):
                    changed.add(PureWindowsPath(output.get("workdir") or ".") / target)
            if shell_code:
                needs.add(Requirement("code"))
            continue
        if name in {"filesystem.write_text", "filesystem.edit_text"}:
            path = output.get("path")
        elif name in {"filesystem.move", "filesystem.copy", "filesystem.trash"}:
            if name != "filesystem.copy":
                source = output.get("source_path") or output.get("path")
                if source:
                    changed.discard(PureWindowsPath(source))
            path = output.get("destination_path")
        else:
            continue
        if path:
            changed.add(PureWindowsPath(path))
    for path in changed:
        suffix = path.suffix.lower()
        if suffix in _DOCUMENTS:
            needs.add(Requirement("document", path))
        if suffix in _UI:
            needs.add(Requirement("ui", path))
        if suffix in _CODE:
            needs.add(Requirement("code", path))
    if skips & {"inspect", "visual", "layout", "screenshots", "screenshot"}:
        needs = {n for n in needs if n.kind not in {"document", "ui"}}
    if "document" in skips:
        needs = {n for n in needs if n.kind != "document"}
    if skips & {"browser", "ui"}:
        needs = {n for n in needs if n.kind != "ui"}
    if skips & {"test", "tests", "unit test", "unit tests"}:
        needs = {n for n in needs if n.kind not in {"test", "code"}}
    if "build" in skips:
        needs = {n for n in needs if n.kind != "build"}
    return needs


_HINTS = {
    "document": "Use project.inspect kind=document on each final file, then project.assess for every delivered page.",
    "assessment": "Review the images with project.assess. Inspect any remaining pages of the same revision.",
    "ui": "Use project.inspect on the affected browser or desktop UI and exercise the changed behavior.",
    "code": "Run a relevant project.verify test or build in each changed project.",
    "test": "Run the requested focused tests with project.verify kind=test.",
    "build": "Run the requested build with project.verify kind=build.",
}


def _report_write(item):
    """Only a successful structured write to a verification log is ancillary."""
    if not item.result.success or item.call.capability not in {"filesystem.write_text", "filesystem.edit_text"}:
        return False
    path = (item.result.output or {}).get("path")
    return bool(path and re.fullmatch(r"(?:verification|test)[_ -]report\.(?:txt|md)",
                                      PureWindowsPath(path).name, re.I))


def _gate_goal(calls):
    # Keep the durable, conservative goal unchanged. For code checks, a
    # structured verification log write does not change the tested source.
    # Never infer the write set of a shell command from its text.
    goal = TaskGoal(goal_id="turn-1", objective="", evidence_version=2)
    original = replay_goal(goal, calls)
    if not any(c.stale and c.kind in {"build", "test"} for c in original.verification):
        return original
    relevant = [item for item in calls if not _report_write(item)]
    if len(relevant) == len(calls):
        return original
    code = {c.call_id: c for c in replay_goal(goal, relevant).verification if c.kind in {"build", "test"}}
    return original.model_copy(update={"verification": tuple(
        code.get(c.call_id, c) for c in original.verification)})


def shell_after_checks(calls, batch_start):
    """Warn at the point of invalidation, before the next proposed finish."""
    if not any(shell_may_mutate(i.call) and i.result.success for i in calls[batch_start:]):
        return False
    for i in reversed(calls[:batch_start]):
        if i.result.success and shell_may_mutate(i.call):
            return False
        if i.result.success and i.call.capability in {"project.verify", "project.inspect"}:
            return True
    return False


def _document_hint(need, view):
    suffix = need.target.suffix.lower() if need.target else need.suffix
    label = suffix[1:].upper() if suffix in _DOCUMENTS else "Document"
    if view and view.page_count:
        return f"{label} has {view.assessed_pages or 0}/{view.page_count} pages assessed. " + _HINTS["assessment"]
    return f"{label} needs a current inspection. " + _HINTS["document"]


def verification_handoff(calls, deliveries, notes):
    """Show local facts, never shell output, unverified model prose or private directories."""
    goal = _gate_goal(calls)
    views = {v.call_id: v for v in inspection_records(goal, calls, deliveries)}
    files, checks = {}, {}
    for item in calls:
        output = item.result.output or {}
        if item.result.success and item.call.capability in {
                "filesystem.write_text", "filesystem.edit_text", "filesystem.copy", "filesystem.move"}:
            path = output.get("destination_path") or output.get("path")
            if name := _target_name(path):
                files[path] = f"- Wrote `{name}`."
    for check in goal.verification:
        view = views.get(check.call_id)
        name = _target_name(check.project_path) or "target"
        status = "passed" if check.passed else "did not pass"
        if view and view.kind == "document" and view.page_count:
            if check.stale and check.passed:
                status = "rendered earlier"
            elif check.passed:
                status = f"{view.assessed_pages or 0}/{view.page_count} pages assessed"
        if check.stale:
            status += ", needs a fresh check after later operations"
        checks[check.kind, check.project_path] = f"- `{name}` ({check.kind}) — {status}."
    lines = [*files.values(), *checks.values()]
    if not lines:
        lines.append("- No file saves or verification results were confirmed by structured tools.")
    return "\n".join(["**Work recorded so far**", *lines[-20:], *notes])


def verification_gate(request, calls, advertised, deliveries, *, vision, progress=None):
    """Return fixed missing-check instructions and qualifications, without private paths."""
    needs = _requirements(request, calls)
    if not needs:
        return (), ()
    goal = _gate_goal(calls)
    receipts = {item.result.call_id: item.result for item in calls}
    views = {}
    if any(n.kind in {"ui", "document"} for n in needs):
        views = {v.call_id: v for v in inspection_records(goal, calls, deliveries)}
    missing, notes = set(), set()
    for need in needs:
        visual = need.kind in {"ui", "document"}
        capability = "project.inspect" if visual else "project.verify"
        if capability not in advertised:
            notes.add(f"{capability} was unavailable for the {need.kind} check.")
            continue
        issue, blocker, view = need.kind, None, None
        stale = False
        for check in reversed(goal.verification):
            if not need.matches(check):
                continue
            if check.stale:
                stale = True
                continue
            result = receipts[check.call_id]
            output = result.output or {}
            if result.error and result.error.code in _BLOCKED:
                blocker = f"The {need.kind} check was blocked ({result.error.code.value})."
                break
            if not result.success:
                continue
            if not visual:
                if type(output.get("exit_code")) is int and output.get("stop_reason") is None:
                    if not check.passed:
                        notes.add(f"The {check.kind} command failed.")
                    issue = None
                    break
                continue
            if output.get("failure_kind") in {"office_renderer_unavailable", "office_runtime_invalid",
                                              "pdf_renderer_unavailable", "office_content_blocked"}:
                blocker = f"The {need.kind} inspection was unavailable or blocked."
                break
            view = views[check.call_id]
            if not view.inspection_complete:
                continue
            if need.kind == "document":
                if not check.artifact_sha256 or not view.page_count:
                    continue
                if PureWindowsPath(check.project_path).suffix.lower() == ".xlsx" and (
                        output.get("spreadsheet_recalculation") != "forced_on_load"):
                    continue
                reviewed = view.assessed_pages == view.page_count
            else:
                if not any(r.captured for r in view.regions) and (
                        not check.interaction_assertions or re.search(r"\bvisual(?:ly)?\b", request, re.I)):
                    continue
                reviewed = all(r.delivered and r.model_assessment in {"defect", "no_defect_seen"}
                               for r in view.regions if r.captured)
            if not reviewed:
                if not vision or "project.assess" not in advertised:
                    blocker = "Visual assessment was unavailable for the selected model or tool set."
                else:
                    issue = "assessment"
                break
            if not check.passed or any(r.model_assessment == "defect" for r in view.regions):
                notes.add(f"The {need.kind} inspection recorded a failure or defect.")
            issue = None
            break
        if blocker:
            notes.add(blocker)
        elif issue:
            if progress is not None:
                # Count distinct verified pages, not attempts or model claims.
                progress[need] = (1 + (view.assessed_pages or 0)
                                  if issue == "assessment" and view else 0)
            hint = _HINTS[issue]
            if need.kind == "document":
                hint = _document_hint(need, view if issue == "assessment" else None)
            if stale and issue != "assessment":
                hint = "Earlier evidence became stale after later operations. " + hint
            missing.add(hint)
    return tuple(sorted(missing)), tuple(sorted(notes))
