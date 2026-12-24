"""Bounded guidance for inspection discovery and recovery."""
import re

from app.capabilities.contracts import CapabilityErrorCode


DOCUMENT_GUIDANCE = (
    "For approved PDF, DOCX, PPTX or XLSX deliverables, check the final file with project.inspect "
    "kind=document, project_path=<exact file>, pages=[1], timeout_seconds=60. "
    "Desktop can use application-local LibreOffice independently of shell PATH. "
    "XLSX requests Calc recalculation on a disposable copy. Original caches stay unchanged. "
    "Compare the returned formula_values with figures computed from the source data. "
    "Correct or report excel_problems, because page images may not show them. Review returned images for clipping, overlaps and readability. "
    "Compare titles, signs, units and labels with the source data. A tidy chart can still state the opposite. "
    "For full review use batches of up to five print pages. Otherwise sample relevant pages and disclose gaps. "
    "Respect skipped checks, screenshot restrictions and denied approvals."
)

_DOCUMENT_FILE = re.compile(r"\.(?:xlsx|docx|pptx|pdf)\b", re.IGNORECASE)
_OFFICE_PROBE = re.compile(r"\b(?:soffice|libreoffice|excel\.application|excel\.exe)\b", re.IGNORECASE)


def document_followup(calls, advertised, seen):
    """Offer bounded, fixed hints per run. Never quote untrusted output."""
    if "project.inspect" not in advertised:
        return ""
    signals = set()
    for item in calls:
        if item.call.capability == "project.inspect" and item.call.arguments.get("kind") == "document":
            seen.add("inspection")
            error = item.result.error
            if error and error.code == CapabilityErrorCode.INVALID_ARGUMENTS and "repair" not in seen:
                seen.add("repair")
                return ("Correct the rejected document inspection within the approved scope. Use distinct one-based "
                        "pages, capture_screenshots=true, steps=[], server_arguments=[] and null url, pid and "
                        "server_executable. Keep normal approvals. Invalid arguments do not establish renderer availability.")
            return ""
        if item.call.capability != "shell.run" or not item.result.success:
            continue
        output = item.result.output or {}
        if not output.get("command_completed"):
            continue
        for value in (item.call.arguments.get("command"), output.get("output")):
            if isinstance(value, str):
                if _DOCUMENT_FILE.search(value):
                    signals.add("file")
                if _OFFICE_PROBE.search(value):
                    signals.add("probe")
    if "inspection" not in seen and signals - seen:
        seen.update(signals)
        return ("Shell discovery or export results cannot establish whether the built-in renderer works. "
                "Before reporting a limitation, if review is in scope, use project.inspect kind=document "
                "on the exact approved file with pages=[1], timeout_seconds=60. Check its receipt and images. "
                "Respect denials and skipped checks. Do not replay writes.")
    return ""


INSPECTION_REPAIR_GUIDANCE = (
    "A requested browser check did not complete: its arguments were rejected or no preview server was started. "
    "This is not evidence that browser inspection is unavailable. Correct the request in this task. "
    "server_executable requires a canonical absolute .exe path (use Host locations.python_executable), "
    "or the supported npm alias; keep command arguments separate and match the server port to url. "
    "Computed properties allow only opacity, transform, visibility, display, position and --custom-properties. "
    "Every corrected command still needs its normal approval. Do not replay settled changes or uncertain operations. "
    "Respect cancellation, denied permission and any user instruction to skip checks. If correction is genuinely blocked, "
    "report the concrete blocker and leave visual verification explicitly unfinished."
)


def needs_inspection_repair(call, result):
    if call.capability != "project.inspect" or call.arguments.get("kind") != "browser":
        return False
    if not result.success:
        return result.error is not None and result.error.code in {
            CapabilityErrorCode.INVALID_ARGUMENTS, CapabilityErrorCode.NOT_FOUND}
    output = result.output or {}
    return (output.get("failure_kind") == "preview_navigation_failed"
            and output.get("preview_server_started") is False)
