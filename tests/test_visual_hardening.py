"""Synthetic, offline Chromium pages with scripted (never live) model reports."""
import json
from pathlib import Path
import socket
from statistics import median
import sys
from time import perf_counter

import pytest

from app.agent.contracts import AgentRunStatus
from app.capabilities import project_verification as verification
from app.inference.protocol import ModelResponse
from app.runtime.inspection_worker import load_bundled_browser_msvc
from app.runtime.layout_diagnostics import layout_diagnostics
from tests.test_inspection_assessment import assess
from tests.test_t3_inspection_followthrough import image_messages, inspector
from tests.test_t3_orchestration import call, run_arguments


COPY = ("Soft oak arms frame a deep seat with a fine wool cover. The back is curved to support "
        "your shoulders as you sit and read.")
PAGE = """<!doctype html><link rel="icon" href="data:,"><style>
body{margin:20px;font:16px/1.35 Arial}
figure{margin:0;position:relative;background:tan;height:90px}
.badge{position:absolute;background:white;left:8px;top:8px}
header,footer{position:relative}
h1{font-size:32px;margin:10px 0}
button{height:48px;width:210px}
.label{width:50px}
.description{max-width:440px}
</style><figure><span class="badge">New</span></figure>
<header><h1>Oak lounge chair</h1><span class="price">$840</span></header>
<div class="label">In stock</div>
<p class="description">""" + COPY + """</p>
<footer><button><span>Add to bag</span></button><div class="cover"></div></footer>"""
BROKEN = PAGE + """<style>
.price{position:absolute;top:9px;left:62px;background:white}
.cover{position:absolute;top:0;left:125px;width:86px;height:48px;background:tan}
.description{max-width:104px}
</style>"""


def preview(args):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return dict(args, url=f"http://127.0.0.1:{port}/",
                server_arguments=["-m", "http.server", str(port), "--bind", "127.0.0.1"])


AUTOMATED_ONLY = """Inspect the webpage using automated browser checks only.

Do not capture screenshots or perform visual assessment.

Report what the automated checks establish, what remains visually unverified, and finish without performing additional verification."""


def guard_against_screenshots(monkeypatch, app):
    worker = verification.run_worker

    def forbid_screenshots(command, **kwargs):
        spec = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        assert spec["capture_screenshots"] is False
        assert Path(spec["browser_directory"]) == verification.inspection_browser_directory(app / "state")
        # Instrument the actual child. Discarding captured pixels would fail here.
        probe = """
import runpy, sys
from pathlib import Path
from app.runtime.inspection_worker import load_bundled_browser_msvc
_msvc = load_bundled_browser_msvc(Path(sys.prefix))
from playwright.sync_api import Page
def forbidden(*args, **kwargs):
    raise SystemExit(90)
Page.screenshot = forbidden
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        return worker([*command[:-2], "-c", probe, *command[-2:]], **kwargs)

    monkeypatch.setattr(verification, "run_worker", forbid_screenshots)


def test_automated_only_managed_inspection(inspector, monkeypatch, tmp_path):
    from app.agent.goals import TaskGoal, observe_goal
    from app.security.host_access import HostAccessPolicy

    runtime, model, tool, args, _, approvals, _, _, app, project = inspector(real=True)
    (project / "index.html").write_text(BROKEN)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(project / "empty-cache"))
    guard_against_screenshots(monkeypatch, app)
    args = dict(preview(args), capture_screenshots=False, steps=[
        dict(action="text", target="h1", value="Oak lounge chair"),
        dict(action="checkpoint", target="button", label="order", expectation="visible")])
    model.responses = iter([call("project.inspect", args),
        ModelResponse.text("Heading and button checks passed. Layout warnings remain. Appearance visually unverified.")])
    policy = HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)
    result = runtime.run([{"role": "user", "content": AUTOMATED_ONLY}], **run_arguments(app, project, policy))
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 2
    definition = next(d for d in model.requests[0][1] if d.name == "project.inspect")
    assert "capture_screenshots=false" in definition.description
    assert "automated browser checks" in definition.input_schema["properties"]["capture_screenshots"]["description"]
    assert len(approvals) == 1 and "No screenshots" in approvals[0].approval_preview
    settled, = result.settled_calls
    output = settled.result.output
    assert settled.result.success and output["passed"] and output["owned_processes_released"]
    assert [c["passed"] for c in output["checks"]] == [True, True]
    assert "visually unverified" in output["scope"]
    checkpoint, = output["checkpoints"]
    assert checkpoint["rendered"] and checkpoint["in_viewport"]
    for shot in (checkpoint, output):
        assert len(shot["layout_diagnostics"]["findings"]) == 3
        assert not any(key.startswith("screenshot_") for key in shot)
        assert "inspection_pixels" not in shot and "visual_verification_status" not in shot
    assert not tool.take_images(settled.result.call_id) and not image_messages(model.requests[-1][0])
    assert not result.inspection_evidence and not result.inspection_deliveries and not result.delivered_visuals
    goal = TaskGoal(goal_id="turn-1", objective=AUTOMATED_ONLY, evidence_version=2)
    check, = observe_goal(goal, settled).verification
    assert len(check.interaction_assertions) == 2 and not check.visual_observations and check.screenshot_path is None
    summary = result.completion.verification
    automated, = summary.inspections
    assert automated.automated == "passed" and automated.passed_assertions == 2
    assert summary.has_unresolved_findings  # Structural warnings survive a successful run.
    assert all(not r.captured and not r.delivered and r.model_assessment is None for r in automated.regions)


def test_automated_only_missing_browser_can_finish(inspector, monkeypatch):
    _, model, _, args, run, *_ = inspector(real=True)
    monkeypatch.setattr(verification, "inspection_browser_directory", lambda state: None)
    model.responses = iter([call("project.inspect", dict(args, capture_screenshots=False)),
                            ModelResponse.text("Browser unavailable. Appearance remains unverified.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 2
    settled, = result.settled_calls
    receipt = settled.result.output
    assert receipt["failure_kind"] == "browser_executable_missing"
    assert receipt["verification_status"] == "unavailable" and not receipt["preview_server_started"]
    assert not receipt["inspection_complete"] and not result.inspection_evidence
    summary = result.completion.verification
    check, = summary.inspections
    assert summary.has_limitations and check.automated == "unavailable" and not check.regions


def test_screenshot_flag_is_strict_and_browser_only(tmp_path):
    parse = verification.ProjectInspectionArguments
    assert parse(project_path=str(tmp_path), kind="browser", url="http://localhost/").capture_screenshots
    assert parse(project_path=str(tmp_path), kind="desktop", pid=1).capture_screenshots
    with pytest.raises(ValueError, match="Desktop inspection requires capture_screenshots=true"):
        parse(project_path=str(tmp_path), kind="desktop", pid=1, capture_screenshots=False)
    with pytest.raises(ValueError):
        parse(project_path=str(tmp_path), kind="browser", url="http://localhost/", capture_screenshots="false")


def test_cloud_capture_flag_and_pre_upgrade_replay(tmp_path):
    from app.inference.completion import CompletionMetadata
    from app.inference.openai_tools import normalize_responses_calls, responses_input
    from app.inference.protocol import ModelCapabilityCall, ModelCapabilityDefinition
    from tests.test_openai_replay import evidence, history_for
    from tests.test_openai_tools import function

    schema = verification.ProjectInspectionArguments
    definition = ModelCapabilityDefinition(name="project.inspect", description="Inspect",
                                           input_schema=schema.model_json_schema())
    arguments = schema(project_path=str(tmp_path), kind="browser", url="http://localhost/",
                       capture_screenshots=False).model_dump(mode="json")
    response = normalize_responses_calls([function(definition, arguments)], (definition,), CompletionMetadata())
    assert response.capability_calls[0].arguments["capture_screenshots"] is False
    arguments.pop("capture_screenshots")
    raw = function(definition, arguments)
    assert normalize_responses_calls([raw], (definition,), CompletionMetadata()).protocol_failure
    old = ModelCapabilityCall(provider_call_id="call_exact_1", capability="project.inspect", arguments=arguments)
    assert responses_input(history_for(evidence([raw]), (old,)), (definition,))[0] == raw


@pytest.mark.parametrize("extra", [
    {"inspection_pixels": {"screenshot.png": "QQ=="}},
    {"screenshot_sha256": "a" * 64},
    {"checkpoints": [dict(label="order", target="button", screenshot_path="checkpoint-0.png")]},
])
def test_automated_only_rejects_unexpected_image_evidence(tmp_path, monkeypatch, extra):
    from dataclasses import replace
    from tests.test_filesystem_read_text import context

    monkeypatch.setattr(verification, "run_worker", lambda *a, **kw: dict(
        exit_code=0, stop_reason=None, output=json.dumps(dict(passed=True, **extra))))
    tool = verification.ProjectInspectCapability(tmp_path / "state")
    args = dict(project_path=str(tmp_path), kind="browser", url="http://localhost/", capture_screenshots=False,
                steps=[dict(action="checkpoint", label="order", target="button")])
    parsed, ctx = tool.validate_arguments(args), context(tmp_path)
    result = tool.invoke(args, replace(ctx, authorized_resource=str(tool.permission_resource(parsed, ctx)),
                                      authorized_resource_identity=tool.permission_resource_identity(parsed, ctx)))
    assert not result.success and result.error.code.value == "invalid_output"
    assert not tool.take_images(result.call_id)


def test_furniture_preview_edit_reinspect_and_mobile(inspector, monkeypatch):
    _, model, _, args, run, _, _, _, _, project = inspector(real=True)
    monkeypatch.chdir(project)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(project / "unrelated-cache"))
    path = project / "index.html"
    path.write_text(BROKEN)
    args = preview(args)
    model.responses = iter([
        call("filesystem.read_text", {"path": str(path)}, "read"),
        call("project.inspect", args, "before"),
        assess("no_defect_seen", "No issue seen in the captured region."),
        call("filesystem.write_text", {"path": str(path), "text": PAGE}, "edit"),
        call("project.inspect", args, "after"),
        assess("uncertain", "Only the desktop viewport reviewed.", "second"),
        call("project.inspect", dict(args, width=360), "mobile"),
        # A structured HTML edit obligates UI review. Exercise the full
        # correction budget without inventing an assessment for mobile.
        *[ModelResponse.text("Mobile captured without a model review.") for _ in range(3)]])
    result = run()
    assert result.status == AgentRunStatus.INCOMPLETE and len(model.requests) == 10
    assert result.fulfillment == "unfinished" and "project.assess" in result.partial_text
    assert [event.decision for event in result.verification_decisions] == ["retry", "retry", "exhausted"]
    assert all(item.result.success for item in result.settled_calls)
    before, after, mobile = result.inspection_evidence.values()
    old, fresh, narrow = result.completion.verification.inspections
    assert old.stale and not fresh.stale and not narrow.stale
    assert old.regions[0].model_assessment == "no_defect_seen" and old.regions[0].advisory_count == 3
    assert fresh.regions[0].model_assessment == "uncertain" and fresh.regions[0].advisory_count == 0
    assert narrow.regions[0].region == (0, 0, 360, 800) and narrow.regions[0].model_assessment is None
    assert not result.completion.verification.has_unresolved_findings
    assert before["assessment_scope"] == "visible_region" and before["assessment"] == "no_defect_seen"
    assert before["stale"] and before["invalidated_by_save"] and before["invalidated_by"] == result.settled_calls[3].result.call_id
    hints = before["layout_diagnostics"]
    assert hints["region"] == dict(x=0, y=0, width=1280, height=800)
    assert not hints["truncated"]
    findings = {f["category"]: f for f in hints["findings"]}
    assert len(hints["findings"]) == 3 and set(findings) == {
        "text_overlap", "control_obstruction", "narrow_text_layout"}, hints
    assert all(f["status"] == "advisory" for f in hints["findings"])
    assert findings["text_overlap"]["other"] == "h1"
    assert findings["control_obstruction"]["intercepted"] == 6
    text = findings["narrow_text_layout"]
    assert text["element"] == "p.description" and text["short_lines"] >= 4
    assert text["line_count"] >= 5 and text["width_px"] == 104 and len(text["excerpt"]) <= 40
    assert "3 layout advisories" in model.requests[3][0][0]["content"]
    assert "narrow_text_layout" in model.requests[3][0][0]["content"]
    assert before["reinspected_by"] == list(result.inspection_evidence)[1]
    assert after["assessment"] == "uncertain" and after["reinspection_of"] == next(iter(result.inspection_evidence))
    assert mobile["assessment"] is None and mobile["reinspection_of"] is None
    for image, width in ((after, 1280), (mobile, 360)):
        assert image["delivered"] and not image["stale"]
        assert image["layout_diagnostics"] == dict(region=dict(x=0, y=0, width=width, height=800),
                                                  findings=[], truncated=False)
    assert run().inspection_evidence == result.inspection_evidence


def test_checkpoint_and_unresolved_final(inspector):
    _, model, _, args, run, *_rest, project = inspector(real=True)
    (project / "index.html").write_text(BROKEN + '<div style="height:2000px"></div>')
    args = dict(preview(args), steps=[dict(action="checkpoint", target="h1", label="offer"),
                                      dict(action="scroll_to", amount=900)])
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Unresolved warnings in offer.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(model.requests) == 2
    checkpoint, final = result.inspection_evidence.values()
    assert checkpoint["section"] == "offer" and checkpoint["delivered"] and checkpoint["assessment"] is None
    assert len(checkpoint["layout_diagnostics"]["findings"]) == 3
    assert final["layout_diagnostics"]["region"]["y"] == 900
    assert final["layout_diagnostics"]["findings"] == []


@pytest.fixture(scope="module")
def browser():
    directory = verification.inspection_browser_directory(None)
    if directory is None:
        pytest.skip("Requires the existing managed Chromium bundle")
    _msvc = load_bundled_browser_msvc(Path(sys.prefix))
    from playwright.sync_api import sync_playwright
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(directory))
        patch.delenv("PLAYWRIGHT_NODEJS_PATH", raising=False)
        with sync_playwright() as driver:
            instance = driver.chromium.launch(headless=True)
            try:
                yield instance
            finally:
                instance.close()


@pytest.fixture
def page(browser):
    page = browser.new_page()
    try:
        yield page
    finally:
        page.close()


def test_both_clipping_axes_and_positioned_panel(page):
    page.set_content("""<style>p{width:110px;overflow:hidden;font:16px Arial}</style>
        <p style="white-space:nowrap">A sentence extending past the right edge.</p>
        <p style="height:22px"><span>A sentence extending past the bottom edge.</span></p>
        <div style="position:relative"><h2>Chair details</h2>
        <div style="position:absolute;background:white;inset:0"></div></div>""")
    horizontal, vertical, panel = layout_diagnostics(page)["findings"]
    assert horizontal["category"] == vertical["category"] == "text_clipping"
    assert horizontal["horizontal_px"] > 10 and vertical["vertical_px"] > 10
    assert panel["category"] == "heading_obstruction"


def test_intentional_layers_truncation_and_private_controls(page):
    page.set_content("""<style>p{width:80px}button{width:160px;height:40px}
        .layer{position:absolute;inset:0;background:tan}</style>
        <div style="position:relative"><button>Order</button>
        <span class="layer" style="pointer-events:none"></span><span class="layer" role="tooltip">Info</span></div>
        <button style="width:32px">+</button><input value="private form value">
        <p style="overflow:hidden;white-space:nowrap;text-overflow:ellipsis">""" + COPY + """</p>
        <p style="display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden">""" + COPY + """</p>
        <details><summary>More</summary><p>""" + COPY + """</p></details>
        <p hidden>""" + COPY + """</p><p style="opacity:0">""" + COPY + """</p>
        <div style="height:0;overflow:hidden"><p>""" + COPY + """</p></div>
        <p contenteditable>private """ + COPY + """</p><p style="writing-mode:vertical-rl">""" + COPY + "</p>")
    assert layout_diagnostics(page)["findings"] == []


def test_diagnostics_do_not_execute_page_hooks_or_actions(page):
    page.set_content(BROKEN + """<script>
        window.calls = 0;
        document.elementFromPoint = () => { window.calls++; return null; };
        document.querySelector('button').onclick = () => window.calls++;
        </script>""")
    assert len(layout_diagnostics(page)["findings"]) == 3
    assert page.evaluate("window.calls") == 0
    page.close()
    assert layout_diagnostics(page) == {"unavailable": True}


def test_bounded_scan(page):
    page.set_content('<div>' + '<i></i>'*10000 + '</div>' + BROKEN)
    hints = layout_diagnostics(page)
    assert hints["truncated"] and not hints["findings"]
    page.set_content('<p style="width:80px">' + 'long '*5000 + '</p>' +
                     '<div style="position:fixed;inset:0">Overlapping content</div>'*30)
    hints = layout_diagnostics(page)
    assert hints["truncated"] and 0 < len(hints["findings"]) <= 5
    assert len(json.dumps(hints)) <= 4096


def test_measure_diagnostic_round_trip(page):
    for name, html in (("offer", BROKEN), ("corrected", PAGE)):
        page.set_content(html)
        durations = []
        for _ in range(10):
            start = perf_counter()
            hints = layout_diagnostics(page)
            assert "findings" in hints
            durations.append((perf_counter()-start)*1000)
        size = len(json.dumps(hints, separators=(",", ":"), ensure_ascii=False).encode())
        print(f"{name} median {median(durations):.2f} ms, {size} UTF-8 bytes")
        assert size <= 4096
