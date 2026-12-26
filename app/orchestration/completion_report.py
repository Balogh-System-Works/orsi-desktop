"""State what this run checked, next to the model's answer. Never withhold the answer.

The model decides that work is finished. Receipts cannot establish that a
request was fulfilled, so nothing here can reject, reopen or replace a settled
answer. The report adds the facts a reader needs: recorded failures, gaps in
the checks that ran, and checks the user asked for that have no result.

One follow-up request per run is the only cost this module can cause. It needs
a check in the user's own words and receipts showing that it never ran, could
be corrected, or covers content that was changed afterwards.
"""
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
import re
from time import time_ns

from app.agent.contracts import VerificationDecision
from app.agent.inspection_images import inspection_evidence
from app.agent.progress import _target_name
from app.agent.source_evidence import STRUCTURED_CHANGES, changed_since, path_key, shell_may_mutate
from app.capabilities.contracts import CapabilityErrorCode as Code


# --- Checks requested by the user -------------------------------------------

_DOCUMENTS = {
    ".xlsx": r"\b(?:xlsx|workbooks?|spreadsheets?|excel)\b",
    ".pdf": r"\bpdfs?\b",
    ".docx": r"\b(?:docx|word documents?)\b",
    ".pptx": r"\b(?:pptx|powerpoint|slide decks?|presentations?)\b",
}
_UI = r"\b(?:browser|preview|ui|website|web ?page|web app|desktop app|landing page|page visually)\b"
_SKIP = re.compile(
    r"(?:^|[.!?,;\n]\s*|\band\s+|(?=\bwithout\b))(?:please\s+)?(?:skip|omit|do not|don't|no|without)"
    r"\s+(?:(?:run|running|perform|do|use|the|any|all)\s+)*"
    r"(?P<scope>browser|visual|layout|screenshots?|ui|document|build|tests?|unit tests?|verification|checks?|verify|inspect)"
    r"(?:\s+(?:checks?|verification|tests?|inspection|review|needed|required|this time|it yet|yet))*"
    r"(?=\s*(?:$|[.!?,;\n]|(?:and|but)\b))")
_VERBS = r"(?:check|inspect|review|verify|validate|test|run|execute|perform)"
_CLAUSE = re.compile(r"[;!?\n]|\.(?=\s|$)|(?:\b(?:and|then|but)|,)\s+(?=(?:then\s+)?" + _VERBS + r"\b)")
# A check is an instruction at the start of a clause. "An app that lets users
# review PDFs" describes a feature.
_CHECK = re.compile(r"^[\s\-*•\d.)]*(?:(?:please|then|also|finally|and|must|make sure to|be sure to)\s+)*"
                    r"(?P<verb>" + _VERBS + r")\b(?P<target>.*)", re.DOTALL)
# "The tests must pass" and "make sure the PDF is reviewed" ask for a check too.
_REQUIRED = re.compile(r"^(?=.*\b(?:make sure|ensure|must|until)\b)(?=.*(?:\b(?:tests?|build)\b.*\b(?:pass|passes|passed|succeeds?)\b"
                       r"|\b(?:verified|validated|reviewed|inspected|checked|tested)\b))"
                       r"[\s\-*•\d.)]*(?:(?:please|also|finally|make sure|ensure|that)\s+)*(?P<target>.*)", re.DOTALL)
_VISUAL = re.compile(r"\b(?:visual(?:ly)?|layout|render(?:s|ed|ing)?|appearance|screenshots?|browser)\b")
_EVERYTHING = re.compile(r"^\s*(?:everything|all(?: \w+)? (?:files|outputs|deliverables)"
                         r"|(?:it|them|the (?:final )?(?:result|outputs?|deliverables?)))\s*$"
                         r"|^\s*(?:everything|all (?:files|outputs|deliverables))\b")
_MANDATORY = re.compile(r"\b(?:all checks must pass|verification (?:is )?(?:required|mandatory))\b")
_EVERY_PAGE = re.compile(r"\b(?:every|each|all)(?: \w+)? pages?\b|\bpage[- ]by[- ]page\b|\bexhaustive(?:ly)?\b")
_FILE = re.compile(r"""["'`]([^"'`\r\n]+\.(?:docx|xlsx|pptx|pdf))["'`]"""
                   r"""|(?<![\w./\\-])((?:[a-z]:[\\/])?[\w./\\-]+\.(?:docx|xlsx|pptx|pdf))\b""")


@dataclass(frozen=True)
class Check:
    kind: str  # test, build, ui, document, code (test or build) or any
    name: str = ""  # Lowercase file name, or only its extension
    every_page: bool = False
    # "Review the PDF" can also mean "read it". It is a check only when the run
    # changed something.
    may_mean_reading: bool = False
    visual: bool = False  # An automated pass alone does not answer the request

    @property
    def label(self):
        if self.kind == "document":
            return self.name[1:].upper() if self.name in _DOCUMENTS else self.name
        return {"test": "Tests", "build": "Build", "ui": "UI", "code": "Tests or build"}.get(self.kind, "Verification")

    def covers(self, seen):
        if self.kind == "any":
            return True
        if self.kind == "document":
            return seen.kind == "document" and PureWindowsPath(seen.path).name.casefold().endswith(self.name)
        return seen.kind in {"ui": {"browser", "desktop"}, "code": {"test", "build"}}.get(self.kind, {self.kind})


def _artifacts(text, every_page=False, reading=False):
    names = {PureWindowsPath(quoted or bare).name for quoted, bare in _FILE.findall(text)}
    found = {Check("document", name, every_page, visual=True) for name in names}
    # Remove file names first. "Verify a.pdf" asks for one file, not every PDF.
    text = _FILE.sub(" ", text)
    found.update(Check("document", suffix, every_page, reading, True) for suffix, words in _DOCUMENTS.items() if re.search(words, text))
    if re.search(_UI, text):
        found.add(Check("ui", may_mean_reading=reading, visual=bool(re.search(r"\b(?:visual(?:ly)?|layout|appearance)\b", text))))
    return found


def requested_checks(request, *guidance):
    """Return checks the user literally asked for. File types and features never add one.

    Guidance is what the user added later. It can ask for more checks or skip earlier ones.
    """
    found = set()
    for text in (request, *guidance):
        asked, skips = _asked_checks(text)
        found = _without(found, skips) | asked
    return tuple(sorted(found, key=lambda c: (c.kind, c.name)))


def _asked_checks(request):
    text = request.casefold().replace("’", "'").strip()
    # Quoted and fenced examples are not instructions.
    text = re.sub(r"```.*?(?:```|$)", " ", text, flags=re.DOTALL)
    text = re.sub(r"(?m)^[ \t]*>.*$", "", text)
    skips = {match["scope"].removeprefix("unit ").rstrip("s")
             for match in _SKIP.finditer(re.sub(r'"[^"\n]*"|`[^`\n]*`', " ", text))}
    if skips & {"verification", "verify", "check"}:
        return set(), skips
    text = _SKIP.sub(" ", text)
    found = set()
    everything = bool(_MANDATORY.search(text))
    for clause in _CLAUSE.split(text):
        match = _CHECK.match(clause or "")
        required = None if match else _REQUIRED.match(clause or "")
        if not match and not required:
            continue
        verb, target = (match["verb"], match["target"]) if match else ("verify", " " + required["target"])
        every_page = bool(_EVERY_PAGE.search(target))
        reading = verb in {"check", "review"} and not every_page and not _VISUAL.search(target)
        checking = verb not in {"run", "execute", "perform"}
        if checking and _EVERYTHING.search(target):
            everything = True
            continue
        if re.search(r"\b(?:tests?|pytest|unittest)\b", target) or verb == "test" and re.search(
                r"\b(?:project|code|app)\b", target) and not re.search(_UI, target):
            found.add(Check("ui") if re.search(r"\b(?:browser|ui) tests?\b", target) else Check("test"))
        if re.search(r"^\s+(?:the |a )?(?:\w+ )?build\b", target):
            found.add(Check("build"))
        if checking or re.search(r"\b(?:checks?|verification|inspection|review)\b", target):
            found |= _artifacts(target, every_page, reading)
            if checking and re.search(r"\b(?:code|script|module|backend|api)\b", target):
                found.add(Check("code", may_mean_reading=reading))
            if every_page and not any(c.kind == "document" for c in found):
                found |= {c for c in _artifacts(text, True) if c.kind == "document"}
    if everything:
        found |= _artifacts(text, bool(_EVERY_PAGE.search(text))) or ({Check("any")} if not found else set())
    return _without(found, skips), skips


def _without(found, skips):
    if skips & {"verification", "verify", "check"}:
        return set()
    if skips & {"inspect", "visual", "layout", "screenshot"}:
        found = {c for c in found if c.kind not in {"document", "ui"}}
    if skips & {"browser", "ui"}:
        found = {c for c in found if c.kind != "ui"}
    for scope, kinds in (("document", {"document"}), ("test", {"test", "code"}), ("build", {"build"})):
        if scope in skips:
            found = {c for c in found if c.kind not in kinds}
    return found


# --- Recorded checks ---------------------------------------------------------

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
    if kind == "document_size_limit":
        return "too_large"
    if kind in {"pdf_unreadable", "office_open_failed", "slide_count_mismatch"}:
        return "document_unreadable"
    if (not result.success or output.get("stop_reason") or kind
            or output.get("inspection_complete") is False):
        return "interrupted"
    if output.get("passed") is False or output.get("model_assessment") == "defect":
        return "finding"
    return None


_UNFINISHED = {
    "cancelled": "the check was cancelled",
    "denied": "the check was not permitted",
    "missing_capability": "the required tool or renderer was unavailable",
    "infrastructure_blocked": "the inspection service could not start",
    "inaccessible": "the target was inaccessible",
    "preview_not_found": "the page returned HTTP 404",
    "preview_unreachable": "the page could not be reached",
    "invalid_request": "the check could not start with the given arguments",
    "inconsistent": "the check did not return a consistent result",
    "timeout": "the check timed out",
    "too_large": "the file is too large for this check",
    "interrupted": "the check did not finish",
}
# The model can fix these with a different call. Repeating the same call
# cannot fix a missing renderer, a denial or a timeout.
_CORRECTABLE = {"preview_not_found", "preview_unreachable", "invalid_request", "inconsistent"}


@dataclass
class _Seen:
    """One recorded check. `changed` needs a confirmed change to what it covered."""
    call_id: str
    kind: str
    path: str
    cause: str | None
    output: dict
    changed: bool
    images: list
    started: bool = True  # False when the arguments were rejected before any work

    @property
    def conclusive(self):
        return self.cause in {None, "finding", "document_unreadable"}

    @property
    def label(self):
        return {"test": "Tests", "build": "Build", "browser": "UI", "desktop": "UI"}.get(
            self.kind) or _target_name(self.path) or "Document"


def _recorded(calls, deliveries, current):
    images = {}
    for image in inspection_evidence(calls, deliveries).values():
        images.setdefault(image["call_id"], []).append(image)
    recorded = []
    for index, item in enumerate(calls):
        if item.call.capability not in {"project.verify", "project.inspect"} or item.result.is_undispatched_refusal:
            continue
        output, arguments = item.result.output or {}, item.call.arguments
        path, kind = output.get("project_path") or arguments.get("project_path"), arguments.get("kind")
        if not isinstance(path, str) or kind not in {"test", "build", "browser", "desktop", "document"}:
            continue
        cause = failure_class(item.result)
        if kind == "document" and output.get("document_stamp") and current is not None:
            # The file itself is the authority. A shell command that left it
            # alone cannot invalidate the review, and one that replaced it does.
            changed = not current(output)
        else:
            changed = changed_since(calls, index, path, kind)
        recorded.append(_Seen(item.result.call_id, kind, path, cause, output, changed,
                              images.get(item.result.call_id, []),
                              item.result.error is None or item.result.error.code != Code.INVALID_ARGUMENTS))
    return recorded


def _defects(history):
    """Defects reported on content that was neither changed nor captured again later."""
    last = history[-1]
    if last.kind != "document":
        return [image for seen in history if seen is last or not seen.changed
                for image in seen.images if image["assessment"] == "defect" and not image.get("reinspected_by")]
    pages = {image["page"]: image for seen in history if _same_revision(seen, last)
             for image in seen.images if image["assessment"]}
    return [image for image in pages.values() if image["assessment"] == "defect"]


def _same_revision(seen, last):
    return seen.output.get("artifact_sha256") == last.output.get("artifact_sha256")


def _assessed(history):
    """Whether the model recorded any assessment, conclusive or not, of the current content."""
    last = history[-1]
    return any(image["assessment"] for seen in history if not seen.changed and _same_revision(seen, last)
               for image in seen.images)


def _pages(history):
    """Reviewed and total pages of the latest revision. Conflicting totals prove no coverage."""
    last = history[-1]
    same = [seen for seen in history if _same_revision(seen, last) and seen.cause is None]
    totals = {seen.output.get("page_count") for seen in same}
    total = last.output.get("page_count")
    reviewed = {image["page"] for seen in same for image in seen.images
                if image["assessment"] in {"no_defect_seen", "defect"}}
    return (len(reviewed) if len(totals) == 1 else 0), total if type(total) is int else None


@dataclass
class CompletionReport:
    """Facts for the reader. No field here can change the execution status."""
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reminders: list[str] = field(default_factory=list)
    causes: set[str] = field(default_factory=set)
    unchanged: frozenset[str] = frozenset()  # Documents whose current file matches the receipt

    def present(self, answer):
        """Lead with recorded failures. Put remaining notes after the answer."""
        head = "**Failed checks**\n" + "\n".join("- " + line for line in self.failures) + "\n\n" if self.failures else ""
        tail = "\n\n**Verification notes**\n" + "\n".join("- " + line for line in self.notes) if self.notes else ""
        return head + answer[:1_000_000 - len(head) - len(tail)] + tail

    def reminder(self):
        return ("The user asked for the following, and this run has no current result for it. "
                + " ".join(self.reminders)
                + " Do this now if possible, within the user's scope and the normal approvals. Do not rewrite files, repeat "
                "checks that already passed or work around a denial. If it was done another way or cannot be done, say so. "
                "Then give the user the complete final answer. This is the only reminder.")


def completion_report(request, calls, advertised, deliveries, *, vision, current=None, guidance=()):
    report = CompletionReport()
    recorded = _recorded(calls, deliveries, current)
    report.unchanged = frozenset(seen.call_id for seen in recorded if seen.kind == "document"
                                 and seen.output.get("document_stamp") and current is not None and not seen.changed)
    changed = any(item.call.capability in STRUCTURED_CHANGES or shell_may_mutate(item.call) for item in calls
                  if item.result.success)
    checks = [check for check in requested_checks(request, *guidance)
              if changed or not check.may_mean_reading or any(check.covers(seen) for seen in recorded)]
    targets = {}
    for seen in recorded:
        targets.setdefault((seen.kind, path_key(seen.path)), []).append(seen)
    folders = [kind for kind, _ in targets]
    for (kind, _), history in targets.items():
        last = history[-1]
        if (not changed and kind in {"browser", "desktop"} and last.cause == "finding"
                and not any(check.covers(last) for check in checks)):
            # The model wrote this assertion to answer a question about an
            # existing page. Its answer covers the result. Nothing was delivered.
            continue
        label = history[-1].label
        if kind != "document" and folders.count(kind) > 1:
            label += f" ({_target_name(history[-1].path) or 'project'})"
        _describe(report, label, history)
    for check in checks:
        _requested(report, check, recorded, calls, advertised, vision)
    # Order by appearance and state each fact once.
    report.failures = list(dict.fromkeys(report.failures))
    report.notes = list(dict.fromkeys(report.notes))[:20]
    report.reminders = list(dict.fromkeys(report.reminders))
    return report


def _unfinished(report, label, seen):
    report.notes.append(f"{label}: not verified by the last attempt because {_UNFINISHED[seen.cause]}.")
    report.causes.add(seen.cause)


def _describe(report, label, history):
    latest = history[-1]
    if not latest.conclusive and latest.started:
        _unfinished(report, label, latest)
        if latest.kind == "document" and not latest.changed:
            # Some checks can finish before a slow page preview is stopped.
            _formulas(report, label, latest.output)
            _excel(report, label, latest.output)
    settled = [seen for seen in history if seen.conclusive]
    if not settled:
        return
    last = settled[-1]
    later = " It was changed afterwards and not checked again." if last.changed else ""
    if last.cause == "document_unreadable":
        report.failures.append(f"{label}: the file could not be opened for inspection. It may be damaged or protected.{later}")
        report.causes.add(last.cause)
        return
    if last.cause == "finding":
        code = last.output.get("exit_code")
        detail = f" with exit code {code}" if last.kind in {"test", "build"} and type(code) is int else ""
        report.failures.append(f"{label}: the last recorded check failed{detail}.{later}")
        report.causes.add("finding")
        return
    if last.kind == "document" and not last.changed:
        _formulas(report, label, last.output)
        _excel(report, label, last.output)
    defects = _defects(settled)
    if defects:
        pages = sorted({image["page"] for image in defects if type(image["page"]) is int}) if last.kind == "document" else ()
        where = " on page " + ", ".join(map(str, pages)) if pages else ""
        report.failures.append(f"{label}: the visual review recorded a defect{where}.{later}")
        report.causes.add("finding")
        return
    if last.changed:
        report.notes.append(f"{label}: changed after its last check.")
        report.causes.add("stale")
        return
    if last.kind == "document":
        reviewed, total = _pages(settled)
        if total and not _assessed(settled):
            report.notes.append(f"{label}: opened and rendered, but no visual review was recorded.")
        elif total and reviewed < total:
            # Say why the model may truthfully report more pages than this count.
            earlier = any(image["assessment"] for seen in settled if not _same_revision(seen, last) for image in seen.images)
            report.notes.append(f"{label}: {reviewed} of {total} pages were visually reviewed"
                                + (" in the final version. Other reviews cover earlier versions." if earlier else "."))
    elif any(image["assessment"] in {"uncertain", "incomplete"} and not image.get("reinspected_by")
             for seen in settled if not seen.changed for image in seen.images):
        report.notes.append(f"{label}: the visual review is incomplete.")


def _formulas(report, label, output):
    """State what recalculation showed. The cell list stays with the model."""
    errors = output.get("formula_errors")
    if output.get("formula_check") == "unavailable":
        report.notes.append(f"{label}: the formulas could not be recalculated for this check.")
    if not isinstance(errors, dict):
        return
    if count := errors.get("count"):
        verb = "1 formula shows an error" if count == 1 else f"{count} formulas show errors"
        report.failures.append(f"{label}: {verb} after recalculation.")
        report.causes.add("finding")
    if count := errors.get("ambiguous"):
        verb = "1 formula shows" if count == 1 else f"{count} formulas show"
        report.notes.append(f"{label}: {verb} #N/A or #NAME?. This can be intended or a function that only Excel has.")


_EXCEL_FAULTS = {
    "axis_labels": ("1 chart has", "{} charts have", "no axis labels in Excel"),
    "title_overlap": ("1 chart has", "{} charts have", "overlapping titles in Excel"),
    "print_cut": ("1 chart is", "{} charts are", "cut off when printed"),
}


def _excel(report, label, output):
    """State faults that desktop Excel shows. The locations stay with the model."""
    problems = output.get("excel_problems")
    if output.get("excel_check") == "unavailable":
        report.notes.append(f"{label}: could not be checked for problems that only Excel shows.")
    if not isinstance(problems, dict):
        return
    if problems.get("repair"):
        report.failures.append(f"{label}: Excel will report a problem with this file and repair it when it opens.")
    for kind, (one, many, fault) in _EXCEL_FAULTS.items():
        if count := problems.get(kind):
            report.failures.append(f"{label}: {one if count == 1 else many.format(count)} {fault}.")
    report.causes.add("finding")


def _requested(report, check, recorded, calls, advertised, vision):
    matches = [seen for seen in recorded if check.covers(seen)]
    settled = [seen for seen in matches if seen.conclusive]
    visual = check.kind in {"ui", "document"}
    if settled and matches[-1].conclusive and not settled[-1].changed:
        last = settled[-1]
        if last.cause is not None or not check.visual:
            return
        same = [seen for seen in settled if seen.kind == last.kind and path_key(seen.path) == path_key(last.path)]
        if not _assessed(same):
            if last.kind != "document":
                report.notes.append(f"{last.label}: inspected, but no visual review was recorded.")
            gap = f"Review the captured images of {last.label} with project.assess."
        else:
            reviewed, total = _pages(same)
            if not check.every_page or not total or reviewed >= total:
                return
            gap = (f"Review the remaining pages of {last.label} with project.inspect and project.assess "
                   f"({reviewed} of {total} are recorded).")
        if vision and "project.assess" in advertised:
            report.reminders.append(gap)
        return  # The note already states the gap.
    if not matches:
        report.notes.append(f"{check.label}: no check result was recorded.")
    elif not matches[-1].started:
        # Worth stating only because the user asked for this check.
        _unfinished(report, matches[-1].label, matches[-1])
    if check.kind == "any":
        tools = [name for name in ("project.verify", "project.inspect") if name in advertised]
    else:
        tools = ["project.inspect" if visual else "project.verify"]
        if tools[0] not in advertised:
            report.causes.add("missing_capability")
            return
    if not tools or matches and not matches[-1].conclusive and matches[-1].cause not in _CORRECTABLE:
        return
    if not matches and not visual and _tried_in_shell(calls, check.kind):
        return
    reason = ""
    if matches and matches[-1].changed and matches[-1].conclusive:
        reason = " The checked version was changed afterwards."
    elif matches:
        reason = f" In the last attempt {_UNFINISHED[matches[-1].cause]}."
    report.reminders.append(f"{check.label}: use {' or '.join(tools)}.{reason}")


def _tried_in_shell(calls, kind):
    """The shell can run tests too. This only avoids a needless reminder and never counts as a pass."""
    words = {"test": r"test", "build": r"build|compile"}.get(kind, r"test|build|compile")
    return any(item.call.capability == "shell.run" and item.result.success
               and re.search(words, str(item.call.arguments.get("command") or ""), re.IGNORECASE) for item in calls)


class CompletionLog:
    """Decisions for one run. The single reminder survives checkpoints and never resets."""

    def __init__(self, saved=None):
        saved = saved or {}
        self.decisions = [VerificationDecision.model_validate_json(value) for value in saved.get("decisions", ())]
        # Checkpoints saved by the former correction loop used "retries".
        self.reminded = bool(saved.get("reminded", saved.get("retries", 0)))

    def snapshot(self):
        return dict(decisions=[event.model_dump_json() for event in self.decisions], reminded=self.reminded)

    @property
    def qualified(self):
        return bool(self.decisions) and self.decisions[-1].decision == "qualified"

    def decide(self, report, receipt_count, *, final=False):
        """Return True when the run should send its one reminder instead of publishing."""
        remind = bool(report.reminders) and not self.reminded and not final
        self.reminded |= remind
        decision = "retry" if remind else "qualified" if report.failures or report.notes else "accepted"
        self.decisions = [*self.decisions[-6:], VerificationDecision(timestamp_ms=time_ns() // 1_000_000,
            receipt_count=receipt_count, pending=len(report.reminders), causes=tuple(sorted(report.causes)),
            decision=decision)]
        return remind
