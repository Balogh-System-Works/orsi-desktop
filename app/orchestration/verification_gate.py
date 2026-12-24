"""Decide whether a proposed terminal answer has current, scoped check receipts.

Never parse assistant prose for exceptions. Only the current request can waive
checks. Shell output is neither an instruction nor evidence of inspection.
"""
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
import re
from time import time_ns
from urllib.parse import unquote, urlsplit

from app.agent.contracts import VerificationDecision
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
        return set(), set()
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
    return needs, _requested_checks(scope, needs)


def _requested_checks(scope, needs):
    """Only direct check instructions can turn an inferred gap into more model work."""
    required = {need for need in needs if need.kind in {"test", "build"}}
    # Keep unrelated clauses separate. "Run tests. Create a PDF." does not
    # order a second, visual review of every printed page.
    for clause in re.split(r"[;!?\n]|\.(?=\s|$)|(?:\b(?:and|then)|,)\s+(?=" + _ACTION.pattern + ")", scope):
        if re.search(r"\b(?:verify|validate|inspect|check|review) (?:everything|all (?:files|outputs|deliverables))\b"
                     r"|\b(?:all checks must pass|verification (?:is )?(?:required|mandatory))\b", clause):
            return needs
        action = re.search(r"\b(?:check|inspect|review|verify|validate|test(?! report))\b", clause)
        if not action and not re.search(r"\b(?:verification|inspection|visual review|browser tests?)\b", clause):
            continue
        target = clause[action.end():] if action else clause
        if action and re.fullmatch(r"\s+(?:it|them|the (?:final )?(?:result|outputs?|deliverables?))\s*", target):
            return needs
        if re.search(r"\b(?:browser|preview|ui|website|web ?page|web app|desktop app|landing page|page visually)\b", target):
            required.update(n for n in needs if n.kind == "ui")
        if re.search(r"\b(?:code|script|module|backend|api)\b", target):
            required.update(n for n in needs if n.kind == "code")
        named = {PureWindowsPath(a or b) for a, b in _REQUEST_FILE.findall(target)}
        for need in needs:
            if need.kind != "document":
                continue
            suffix = need.target.suffix.lower() if need.target else need.suffix
            names = [name for name in named if name.suffix == suffix]
            if names and need.target:
                if any(need.target == name or (not name.is_absolute() and
                       need.target.parts[-len(name.parts):] == name.parts) for name in names):
                    required.add(need)
            elif re.search(_DOCUMENTS[suffix], target) or re.search(r"\b(?:documents?|every page|all pages)\b", target):
                required.add(need)
    return required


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
        if view and view.automated == "unavailable":
            status = "did not finish"
        elif view and check.passed:
            status = "automated checks passed"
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


def failure_class(result):
    """Classify only structured host facts. Never parse tool text or URLs."""
    output = result.output or {}
    code = result.error.code if result.error else None
    kind = output.get("failure_kind")
    if code == Code.TIMED_OUT or kind in {"office_busy", "timeout", "timed_out"} or output.get("stop_reason") in {
            "timeout", "timed_out"}:
        return "timeout"
    if code == Code.CANCELLED or kind == "cancelled":
        return "cancelled"
    if code in {Code.PERMISSION_DENIED, Code.ISOLATION_REQUIRED} or kind == "office_content_blocked":
        return "denied"
    if code in {Code.UNKNOWN_CAPABILITY, Code.DISABLED_CAPABILITY, Code.EXECUTOR_UNAVAILABLE} or kind in {
            "browser_driver_missing", "browser_executable_missing", "office_renderer_unavailable",
            "pdf_renderer_unavailable"}:
        return "missing_capability"
    if kind in {"office_runtime_invalid", "preview_ownership_unavailable", "browser_launch_failed"}:
        return "infrastructure_blocked"
    if code == Code.INACCESSIBLE:
        return "inaccessible"
    if kind == "preview_navigation_failed":
        return "preview_unreachable"
    if kind == "preview_http_error" and output.get("http_status") == 404:
        return "preview_not_found"
    if code in {Code.INVALID_ARGUMENTS, Code.NOT_FOUND} or kind in {
            "page_out_of_range", "image_limit", "preview_port_in_use", "pdf_viewer_unavailable"}:
        return "invalid_request"
    if code in {Code.INVALID_OUTPUT, Code.CALL_REPLAYED, Code.OUTCOME_UNKNOWN} or kind == "artifact_changed":
        return "inconsistent"
    if kind in {"pdf_unreadable", "office_open_failed", "slide_count_mismatch"}:
        return "document_unreadable"
    if (not result.success or output.get("stop_reason") or kind
            or output.get("inspection_complete") is False):
        return "interrupted"
    if output.get("passed") is False or output.get("model_assessment") == "defect":
        return "finding"
    return None


_BLOCKERS = {
    "cancelled": "the check was cancelled",
    "denied": "the operation was denied by policy or approval",
    "missing_capability": "the required tool or renderer was unavailable",
    "infrastructure_blocked": "the runtime could not start or confirm the verification resource",
    "inaccessible": "the target was inaccessible",
}
_REPAIR = {
    "preview_not_found": "Preview HTTP 404. Check the served root and URL-encoded relative path before retrying.",
    "preview_unreachable": "Preview unreachable. Confirm the URL and start an approved owned server in the inspection if needed.",
    "invalid_request": "Correct the check arguments or prerequisites before retrying.",
    "inconsistent": "The revision or evidence changed. Confirm the final target and obtain fresh evidence.",
    "document_unreadable": "Check the document format, protection and readability before retrying.",
    "timeout": "The check timed out. Check worker availability and narrow the batch without dropping required coverage.",
    "interrupted": "The check did not finish. Check availability, locks and worker limits before retrying.",
}


def _static_preview(arguments):
    args = arguments.get("server_arguments")
    return isinstance(args, list) and "http.server" in args


def _matches_entry(need, check, arguments):
    if (check.kind != "browser" or not need.target or need.target.suffix.lower() not in {".htm", ".html"}
            or not _static_preview(arguments)):
        return True
    # Distinguish multiple static deliverables served from one folder.
    try:
        path = unquote(urlsplit(arguments.get("url") or "").path)
    except (TypeError, AttributeError, ValueError):
        return True  # Let the invalid-arguments receipt drive correction.
    root = PureWindowsPath(check.project_path)
    entry = root / path.lstrip("/")
    if not path or path.endswith("/"):
        return need.target.parent == entry and need.target.name.lower() in {"index.html", "index.htm"}
    return entry == need.target


def _visual_coverage(need, check, view, output, request, goal, current, arguments):
    """Return whether the inspection applies, whether review is complete and any invalidation."""
    if not view.inspection_complete:
        return False, False, "interrupted"
    path = PureWindowsPath(check.project_path)
    if need.kind == "document":
        if current and check.passed and not current(output):
            return False, False, "inconsistent"
        if path.suffix.lower() == ".xlsx" and output.get("spreadsheet_recalculation") != "forced_on_load":
            return False, False, "inconsistent"
        if not check.artifact_sha256 or not view.page_count:
            return False, False, "inconsistent"
        return True, view.assessed_pages == view.page_count, None
    if (check.kind == "browser" and need.target and need.target.suffix.lower() in {".htm", ".html"}
            and _static_preview(arguments)):
        # A listener can serve a different file under the same project root.
        # Compare the approved static entry bytes when a structured save exists.
        saved = next((a for a in goal.artifacts if PureWindowsPath(a.path) == need.target), None)
        if saved and check.artifact_sha256 != saved.saved_sha256:
            return False, False, "inconsistent"
    captures = [r for r in view.regions if r.captured]
    if not captures and (not check.interaction_assertions or re.search(r"\bvisual(?:ly)?\b", request, re.I)):
        return False, False, None
    return True, all(r.delivered and r.model_assessment in {"defect", "no_defect_seen"} for r in captures), None


def _visual_finding(check, matches, views, goal):
    # Page coverage is cumulative. Findings must be cumulative too.
    return not check.passed or any(
        region.model_assessment == "defect"
        for other in matches
        if not other.stale and other.call_id not in goal.superseded_verification
        and other.kind == check.kind and PureWindowsPath(other.project_path) == PureWindowsPath(check.project_path)
        for region in views[other.call_id].regions)


@dataclass
class VerificationPlan:
    """Coverage and disposition are separate. A limitation never counts as a pass."""
    corrections: set[str] = field(default_factory=set)
    blockers: set[str] = field(default_factory=set)
    limits: set[str] = field(default_factory=set)
    progress: dict[Requirement, int] = field(default_factory=dict)
    causes: set[str] = field(default_factory=set)

    def qualify(self, answer):
        # Put the host finding first so a long answer cannot bury or truncate it.
        heading = "**Verification limits**\n" + "\n".join("- " + line for line in sorted(self.limits))
        return (heading + "\n\n**Task report**\n\n" + answer)[:1_000_000]


def _limitation(need, check, view, cause):
    label = {"ui": "UI", "code": "Code"}.get(need.kind, need.kind.title())
    if need.kind == "document":
        suffix = need.target.suffix if need.target else need.suffix
        label = suffix[1:].upper() + " layout"
    if cause in _BLOCKERS:
        return f"{label} remains unverified because {_BLOCKERS[cause]}."
    if check and check.stale:
        if cause == "finding":
            return f"An earlier {label} check found a problem. The final version remains unverified."
        return f"{label} remains unverified after later operations."
    if cause == "preview_not_found":
        return "UI verification stopped at HTTP 404. The preview did not load."
    if cause in _REPAIR:
        return f"{label} remains unverified. " + _REPAIR[cause].split(". ")[0] + "."
    if view and view.page_count:
        return f"{label} was only partially reviewed ({view.assessed_pages or 0}/{view.page_count} pages assessed)."
    if view:
        return f"{label} visual review is incomplete."
    return f"{label} has no matching verification result."


def verification_gate(request, calls, advertised, deliveries, *, vision, current=None):
    """Decide from the newest relevant attempt. Never search past a failure for a pass."""
    plan = VerificationPlan()
    needs, required = _requirements(request, calls)
    if not needs:
        return plan
    goal = _gate_goal(calls)
    receipts = {item.result.call_id: item for item in calls}
    views = {}
    if any(n.kind in {"ui", "document"} for n in needs):
        views = {v.call_id: v for v in inspection_records(goal, calls, deliveries)}
    for need in needs:
        notes = set()
        visual = need.kind in {"ui", "document"}
        capability = "project.inspect" if visual else "project.verify"
        # A missing browser/driver blocks sibling entries too. Do not send
        # the model back to that backend just because their URLs differ.
        matches = [c for c in goal.verification if need.matches(c)
                   and (_matches_entry(need, c, receipts[c.call_id].call.arguments)
                        or failure_class(receipts[c.call_id].result) in {
                            "missing_capability", "infrastructure_blocked"})]
        check = matches[-1] if matches else None
        issue, view, cause = need.kind, None, None
        if check and (not check.stale or failure_class(receipts[check.call_id].result) in _BLOCKERS):
            item = receipts[check.call_id]
            result = item.result
            output = result.output or {}
            cause = failure_class(result)
            if cause in _BLOCKERS:
                detail = f" ({result.error.code.value})" if result.error else ""
                notes.add(f"The {need.kind} check remains unverified because {_BLOCKERS[cause]}{detail}.")
                issue = None
            elif cause in _REPAIR:
                pass  # Only a new approved attempt can settle this requirement.
            elif not visual:
                if type(output.get("exit_code")) is int and output.get("stop_reason") is None:
                    if not check.passed or output["exit_code"] != 0:
                        notes.add(f"The {check.kind} command failed.")
                        cause = "finding"
                    issue = None
            else:
                view = views[check.call_id]
                eligible, reviewed, invalid = _visual_coverage(
                    need, check, view, output, request, goal, current, item.call.arguments)
                if _visual_finding(check, matches, views, goal):
                    notes.add(f"The {need.kind} inspection recorded a failure or defect.")
                    issue, cause = None, "finding"
                elif invalid:
                    cause = invalid
                elif eligible:
                    if reviewed:
                        issue = None
                    elif not vision or "project.assess" not in advertised:
                        notes.add("Visual assessment was unavailable for the selected model or tool set.")
                        issue, cause = None, "missing_capability"
                    elif any(r.captured and not r.delivered for r in view.regions):
                        cause = "interrupted"
                    else:
                        issue = "assessment"
        elif check:
            # Staleness makes an old failure historical, not a clean result.
            # Disclose the observation without claiming the defect persists.
            previous = views.get(check.call_id)
            if failure_class(receipts[check.call_id].result) == "finding" or (
                    previous and any(r.model_assessment == "defect" for r in previous.regions)):
                notes.add(_limitation(need, check, previous, "finding"))
                plan.causes.add("finding")
            cause = "stale"
        if issue and capability not in advertised:
            notes.add(f"{capability} was unavailable for the {need.kind} check.")
            issue, cause = None, "missing_capability"
        if (issue == "document" or issue == "ui" and re.search(r"\bvisual(?:ly)?\b", request, re.I)) and (
                not vision or "project.assess" not in advertised):
            notes.add("Visual assessment was unavailable for the selected model or tool set.")
            issue, cause = None, "missing_capability"
        if cause:
            plan.causes.add(cause)
        if not issue and not notes:
            continue
        # A failed assertion, actual defect, cancellation or denial must
        # never be converted into a successful verification by this policy.
        if need not in required and cause not in {"finding", "denied", "cancelled", "document_unreadable"}:
            if cause == "stale" and notes:
                plan.limits.update(notes)
            else:
                plan.limits.add(_limitation(need, check, view, cause))
            continue
        plan.blockers.update(notes)
        if issue:
            plan.progress[need] = (1 + (view.assessed_pages or 0)
                                   if issue == "assessment" and view else 0)
            hint = _HINTS[issue]
            if need.kind == "document":
                hint = _document_hint(need, view if issue == "assessment" else None)
            if check and check.stale:
                hint = "Earlier evidence became stale after later operations. " + hint
            elif cause in _REPAIR:
                hint = _REPAIR[cause] + " " + hint
            plan.corrections.add(hint)
    return plan


class VerificationProgress:
    """Bounded correction accounting, scoped to one RunStore command."""

    def __init__(self, saved=None):
        saved = saved or {}
        self.decisions = [VerificationDecision.model_validate_json(value) for value in saved.get("decisions", ())]
        self.retries = saved.get("retries", 0)
        self.best = dict(saved.get("best", {}))

    def snapshot(self):
        return dict(decisions=[event.model_dump_json() for event in self.decisions],
                    retries=self.retries, best=dict(self.best))

    def decide(self, plan, receipt_count):
        # Use opaque keys in the private checkpoint. Recompute needs on every proposal.
        from app.conversation.compaction import digest
        pending = {digest([n.kind, str(n.target).casefold(), n.suffix]): count for n, count in plan.progress.items()}
        if plan.blockers:
            decision = "blocked"
        elif not pending:
            decision = "qualified" if plan.limits else "accepted"
        else:
            if any(key not in pending or pending[key] > value
                   for key, value in self.best.items() if value is not None):
                self.retries = 0
            for key in self.best.keys() - pending.keys():
                self.best[key] = None
            for key, count in pending.items():
                best = self.best.get(key, 0)
                if best is not None:
                    self.best[key] = max(best, count)
            if self.retries >= 2 or len(self.decisions) >= 6:
                decision = "exhausted"
            else:
                decision = "retry"
                self.retries += 1
        self.decisions.append(VerificationDecision(timestamp_ms=time_ns() // 1_000_000,
            receipt_count=receipt_count, pending=len(pending), causes=tuple(sorted(plan.causes)), decision=decision))
        return decision
