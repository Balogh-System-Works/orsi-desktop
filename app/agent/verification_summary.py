"""Receipt-scoped terminal metadata. No answer parsing, review requests or task decisions."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.settings.agent_limits import MAX_AGENT_CAPABILITY_CALLS


class _Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class WebEvidence(_Evidence):
    call_id: str = Field(max_length=128)
    retrieval: Literal["page_text", "search_results", "no_results", "redirect", "failed", "unavailable"]
    json_document_validated: bool = False
    retrieval_truncated: bool | None = None
    # Relative to the returned text, which can itself be truncated.
    final_context: Literal["returned_text", "excerpt", "absent"] = "absent"

    @property
    def complete_text_in_context(self):
        return (self.retrieval == "page_text" and self.retrieval_truncated is False
                and self.final_context == "returned_text")


class ReferenceEvidence(_Evidence):
    # Same inventory order and revision keys as the acknowledged coverage ledger.
    inventory_index: int = Field(ge=0, lt=32)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    requirement: Literal["required", "conditional", "optional"]
    applicability: Literal["applicable", "not_applicable", "unresolved"] | None = None
    total_bytes: int
    covered_bytes: int
    final_context_bytes: int


class RegionEvidence(_Evidence):
    # Checkpoints in receipt order followed by the final viewport. No pixels,
    # selectors, page URLs, model prose or diagnostic excerpts are copied here.
    region: tuple[int, int, int, int] | None = None
    captured: bool
    page_number: int | None = Field(default=None, ge=1, exclude_if=lambda v: v is None)
    delivered: bool
    model_assessment: Literal["defect", "no_defect_seen", "uncertain", "incomplete"] | None = None
    advisory_count: int | None = None
    scan_truncated: bool


class InspectionEvidence(_Evidence):
    call_id: str = Field(max_length=128)
    kind: Literal["browser", "desktop", "document"] | None = None
    artifact_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None)
    page_count: int | None = Field(default=None, ge=1, exclude_if=lambda v: v is None)
    assessed_pages: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    screenshots_excluded: bool = Field(default=False, exclude_if=lambda v: not v)
    preview_ownership: Literal["inspection", "external_unconfirmed"] | None = Field(
        default=None, exclude_if=lambda v: v is None)
    automated: Literal["passed", "failed", "unavailable"]
    passed_assertions: int
    failed_assertions: int
    stale: bool
    superseded: bool
    regions: tuple[RegionEvidence, ...] = Field(max_length=5)

    @property
    def inspection_complete(self):
        return self.automated != "unavailable" and bool(self.regions)


class VerificationSummary(_Evidence):
    """Qualifies recorded observations only. Never certifies fulfillment or prose."""
    web: tuple[WebEvidence, ...] = Field(default=(), max_length=MAX_AGENT_CAPABILITY_CALLS)
    references: tuple[ReferenceEvidence, ...] = Field(default=(), max_length=32)
    inspections: tuple[InspectionEvidence, ...] = Field(default=(), max_length=MAX_AGENT_CAPABILITY_CALLS)
    qualified: bool = Field(default=False, exclude_if=lambda value: not value)
    unavailable: bool = False

    @property
    def has_unresolved_findings(self):
        return any(not (item.stale or item.superseded) and (
            item.automated == "failed" or item.failed_assertions or
            any(r.advisory_count or r.model_assessment == "defect" for r in item.regions))
            for item in self.inspections)

    @property
    def has_limitations(self):
        if self.unavailable or self.qualified:
            return True
        for read in self.web:
            if read.retrieval == "search_results":
                continue  # Discovery alone makes no document claim.
            if not read.complete_text_in_context:
                return True
        for ref in self.references:
            if ref.requirement == "optional" or ref.applicability == "not_applicable":
                continue
            if (ref.applicability == "unresolved" or ref.covered_bytes < ref.total_bytes
                    or ref.final_context_bytes < ref.total_bytes):
                return True
        for item in self.inspections:
            if item.superseded:
                continue
            if item.stale or not item.inspection_complete or item.preview_ownership == "external_unconfirmed":
                return True
            if item.kind == "document" and (not item.page_count or item.assessed_pages != item.page_count):
                return True
            for region in item.regions:
                if item.kind == "browser" and (region.advisory_count is None or region.scan_truncated):
                    return True
                if region.captured and region.model_assessment in (None, "incomplete", "uncertain"):
                    return True
        return False


def _web(calls, messages):
    if not any(item.call.capability in {"web.read", "web.search"} for item in calls):
        return
    # Match the internal receipt, never the URL or a reusable provider call ID.
    visible = {}
    for message in messages:
        if message.get("role") == "capability" and message.get("capability") == "web.read":
            result = message["result"]
            if result.get("success"):
                visible[result["call_id"]] = result.get("output") or {}
    for item in calls:
        if item.call.capability not in {"web.read", "web.search"}:
            continue
        result = item.result
        output = result.output or {}
        if not result.success:
            status = ("unavailable" if result.error and result.error.code.value in
                      {"executor_unavailable", "disabled_capability"} else "failed")
        elif item.call.capability == "web.search":
            status = "search_results" if output.get("results") else "no_results"
        elif output.get("status") == "redirect":
            status = "redirect"
        elif output.get("evidence") == "page_text" and isinstance(output.get("text"), str):
            sent = visible.get(result.call_id, {})
            context = "absent"
            if isinstance(sent.get("text"), str):
                context = ("excerpt" if sent.get("context_projected") or sent["text"] != output["text"]
                           else "returned_text")
            yield WebEvidence(call_id=result.call_id, retrieval="page_text", final_context=context,
                retrieval_truncated=output.get("retrieval_truncated", output.get("truncated")),
                json_document_validated=output.get("json_document_validated") is True)
            continue
        else:
            status = "unavailable"
        yield WebEvidence(call_id=result.call_id, retrieval=status)


def _references(coverage, admitted, calls):
    if coverage is None:
        return
    from app.conversation.skill_references import ReferenceCoverage
    # The continuation guard has already verified the admitted pages. Reuse
    # the union operation without mutating cumulative or per-turn deliveries.
    current = ReferenceCoverage(coverage.binding)
    current.delivered((path, start, end) for path, start, end, _ in admitted)
    applicability = coverage.applicability(calls)
    for index, (path, resource) in enumerate(coverage.resources.items()):
        if resource.requirement is None:
            continue
        category = resource.requirement.category
        yield ReferenceEvidence(inventory_index=index, revision=coverage.keys[path], requirement=category,
            applicability=applicability.get(path, "unresolved") if category == "conditional" else None,
            total_bytes=resource.total_text_bytes,
            covered_bytes=sum(b-a for a, b in coverage.ranges.get(path, ())),
            final_context_bytes=sum(b-a for a, b in current.ranges.get(path, ())))


def _region(shot, images):
    image = images.get(shot.get("screenshot_path"), {})
    hints = shot.get("layout_diagnostics") or {}
    bounds = hints.get("region")
    region = tuple(bounds[k] for k in ("x", "y", "width", "height")) if bounds else None
    return RegionEvidence(region=region, page_number=shot.get("page_number"), captured=bool(image), delivered=image.get("delivered", False),
        model_assessment=image.get("assessment"), scan_truncated=hints.get("truncated", False),
        advisory_count=len(hints["findings"]) if "findings" in hints else None)


def _inspections(calls, deliveries, unchanged=frozenset()):
    if not any(item.call.capability == "project.inspect" for item in calls):
        return
    from app.agent.goals import TaskGoal, replay_goal
    # The image join omits screenshot-free calls. Use the same versioned goal
    # rules for their assertions, supersession and observed mutations too.
    goal = replay_goal(TaskGoal(goal_id="turn-1", objective="", evidence_version=2), calls)
    # The goal marks everything stale after a shell command. The host has since
    # compared these documents with their receipts and found the same files.
    goal = goal.model_copy(update={"verification": tuple(
        check.model_copy(update={"stale": False}) if check.call_id in unchanged else check
        for check in goal.verification)})
    yield from inspection_records(goal, calls, deliveries)


def inspection_records(goal, calls, deliveries):
    """Join acknowledged pages and assessments to current revision evidence."""
    from app.agent.goals import path_key
    from app.agent.inspection_images import inspection_evidence
    images = inspection_evidence(calls, deliveries)
    checks = {entry.call_id: entry for entry in goal.verification}
    assessed = {}
    totals = {}
    for item in calls:
        check = checks.get(item.result.call_id)
        if check and check.kind == "document" and check.passed and not check.stale:
            key = path_key(check.project_path), check.artifact_sha256
            totals.setdefault(key, set()).add((item.result.output or {}).get("page_count"))
    for image in images.values():
        check = checks.get(image["call_id"])
        if (check and check.kind == "document" and check.passed and not check.stale
                and image["assessment"] in {"no_defect_seen", "defect"}):
            key = path_key(check.project_path), check.artifact_sha256
            count = (next(iter(totals[key])) if len(totals[key]) == 1 else None)
            if type(count) is int and type(image["page"]) is int and 1 <= image["page"] <= count:
                assessed.setdefault(key, set()).add(image["page"])
    for item in calls:
        if item.call.capability != "project.inspect":
            continue
        result = item.result
        output = result.output or {}
        check = checks.get(result.call_id)
        assertions = check.interaction_assertions if check else ()
        ran = result.success and output.get("inspection_complete") is True
        kind = item.call.arguments.get("kind")
        pages = None
        if kind == "document" and check and not check.stale:
            pages = len(assessed.get((path_key(check.project_path), check.artifact_sha256), ()))
        yield InspectionEvidence(call_id=result.call_id, kind=kind if kind in ("browser", "desktop", "document") else None,
            artifact_sha256=check.artifact_sha256 if check else None, page_count=output.get("page_count"), assessed_pages=pages,
            screenshots_excluded=item.call.arguments.get("capture_screenshots") is False,
            preview_ownership=output.get("preview_ownership"),
            automated=("passed" if check and check.passed else "failed")
                if ran or output.get("verification_status") == "failed" else "unavailable",
            stale=bool(check and check.stale), superseded=result.call_id in goal.superseded_verification,
            passed_assertions=sum(a.passed for a in assertions),
            failed_assertions=sum(not a.passed for a in assertions),
            regions=tuple(_region(shot, images) for shot in [*output.get("checkpoints", []), output]) if ran else ())


def verification_summary(calls, messages, coverage, admitted, deliveries, *, qualified=False, unchanged=frozenset()):
    """Best-effort snapshot for an accepted response, outside execution policy."""
    if not calls and coverage is None and not qualified:
        return None
    sections = {"qualified": True} if qualified else {}
    for name, project, args in (
        ("web", _web, (calls, messages)),
        ("references", _references, (coverage, admitted, calls)),
        ("inspections", _inspections, (calls, deliveries, unchanged)),
    ):
        try:
            entries = tuple(project(*args))
            if entries:
                sections[name] = entries
        except Exception:
            # Keep other evidence and the answer. Never log private tool data.
            sections["unavailable"] = True
    try:
        return VerificationSummary(**sections) if sections else None
    except ValueError:
        return VerificationSummary(unavailable=True)
