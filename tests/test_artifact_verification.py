"""Synthetic files only. Real owned workers and scripted visual assessments."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
from threading import Barrier, Thread
from urllib.parse import quote

import pytest
from reportlab.pdfgen.canvas import Canvas

from app.agent.contracts import AgentRunStatus
from app.capabilities import project_verification as verification
from app.inference.protocol import ModelResponse
from app.runtime import document_inspection as documents
from app.runtime.cancellation import CancellationSource
from tests.test_filesystem_read_text import context
from tests.test_inspection_assessment import assess
from tests.test_t3_inspection_followthrough import inspector, image_messages
from tests.test_t3_orchestration import call


def pdf(text="Example", count=2):
    stream = BytesIO()
    canvas = Canvas(stream, invariant=True, pagesize=(300, 400))
    for page in range(count):
        canvas.drawString(40, 260, f"{text} {page+1}")
        canvas.showPage()
    canvas.save()
    return stream.getvalue()


def invoke(tool, root, args, index=0, source=None):
    ctx = replace(context(root, cancellation=(source or CancellationSource()).token),
                  call_id=f"call-{index}", session_id=f"thread-{index}", turn_id=f"turn-{index+1}")
    parsed = tool.validate_arguments(args)
    ctx = replace(ctx, authorized_resource=str(tool.permission_resource(parsed, ctx)),
                  authorized_resource_identity=tool.permission_resource_identity(parsed, ctx))
    return tool.invoke(args, ctx)


def test_pdf_page_order_and_unassessed_delivery(inspector):
    _, model, tool, _, run, approvals, _, _, _, project = inspector(real=True)
    path = project / "旅 café report.pdf"
    path.write_bytes(pdf())
    args = dict(kind="document", project_path=str(path), pages=[2, 1])
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Pages rendered only.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED and len(approvals) == 1
    receipt = result.settled_calls[0].result
    output = receipt.output
    assert receipt.success and output["passed"], output
    assert output["page_count"] == 2 and output["render_coverage"] == "all"
    assert output["artifact_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert not tool.take_images(receipt.call_id)
    parts = image_messages(model.requests[-1][0])[-1]["content"]
    assert [part["text"] for part in parts[1::2]] == ["Page 2 of 2", "Page 1 of 2"]
    summary = result.completion.verification
    entry, = summary.inspections
    assert [r.page_number for r in entry.regions] == [2, 1]
    assert all(r.delivered and r.model_assessment is None for r in entry.regions)
    assert summary.has_limitations and entry.assessed_pages == 0
    assert "base64" not in result.model_dump_json()


@pytest.mark.parametrize("change", [False, True])
def test_incremental_assessments_bound_to_revision(inspector, change):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    path = project / "draft.pdf"
    path.write_bytes(pdf())
    args = dict(kind="document", project_path=str(path))
    def second(messages):
        if change:
            path.write_bytes(pdf("Changed"))
        return call("project.inspect", dict(args, pages=[2]), "second")
    model.responses = iter([call("project.inspect", args), assess("no_defect_seen", "First only"),
                            second, assess("no_defect_seen", "Second only", "last"), ModelResponse.text("Reviewed.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED
    first, last = result.completion.verification.inspections
    assert first.stale == change and not last.stale
    assert list(result.inspection_evidence.values())[0]["stale"] == change
    assert last.assessed_pages == (1 if change else 2)
    assert len(image_messages(model.requests[-1][0])) == 1
    assert result.completion.verification.has_limitations == change
    assert result.settled_calls[0].result.output["render_coverage"] == "partial"


@pytest.mark.parametrize("name,content,failure", [
    ("bad.pdf", b"broken", "pdf_unreadable"), ("bad.docx", b"broken", "office_open_failed"),
    ("short.pdf", pdf(), "page_out_of_range")])
def test_unreadable_or_out_of_range(tmp_path, name, content, failure):
    tool = verification.ProjectInspectCapability(None)
    path = tmp_path / name
    path.write_bytes(content)
    result = invoke(tool, tmp_path, dict(kind="document", project_path=str(path), pages=[3]))
    assert result.success and result.output["failure_kind"] == failure, result.output
    assert not result.output["inspection_complete"] and not tool.take_images(result.call_id)


def test_document_permission_and_approval(tmp_path):
    tool = verification.ProjectInspectCapability(None)
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf())
    args = dict(kind="document", project_path=str(path))
    parsed = tool.validate_arguments(args)
    ctx = context(tmp_path)
    with pytest.raises(verification.Error):
        tool.permission_resource(parsed, replace(ctx, allowed_read_roots=()))
    identity = tool.permission_resource_identity(parsed, ctx)
    path.write_bytes(pdf("different revision"))
    result = tool.invoke(args, replace(ctx, authorized_resource=str(path), authorized_resource_identity=identity))
    assert not result.success and result.error.code.value == "permission_denied"
    with pytest.raises(ValueError):
        tool.validate_arguments(dict(args, url="http://localhost/"))
    with pytest.raises(ValueError):
        tool.validate_arguments(dict(args, pages=[1] * 6))


def office_file(root, suffix):
    path = root / ("sample" + suffix)
    if suffix == ".docx":
        from docx import Document
        doc = Document()
        doc.add_paragraph("Synthetic")
    else:
        from pptx import Presentation
        doc = Presentation()
        doc.slides.add_slide(doc.slide_layouts[6])
    doc.save(path)
    return path


@pytest.mark.parametrize("suffix", [".docx", ".pptx"])
def test_structure_without_engine_stays_unverified(inspector, monkeypatch, suffix):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    path = office_file(project, suffix)
    monkeypatch.setattr(verification, "_office_engine", lambda path: None)
    model.responses = iter([call("project.inspect", dict(kind="document", project_path=str(path))),
                            ModelResponse.text("Layout unverified.")])
    result = run()
    assert result.status == AgentRunStatus.COMPLETED
    output = result.settled_calls[0].result.output
    assert output["structure_reopened"] and output["visual_verification_status"] == "incomplete"
    assert result.completion.verification.inspections[0].automated == "unavailable"
    assert not result.inspection_evidence


def test_render_exception_and_changed_source(tmp_path, monkeypatch):
    path = tmp_path / "draft.pdf"
    path.write_bytes(pdf())
    def change(*args):
        path.write_bytes(pdf("replacement"))
        return dict(passed=True)
    spec = dict(project_path=str(path), document_revision=documents.file_revision(path.stat()))
    monkeypatch.setattr(documents, "_render_pdf", change)
    assert documents.inspect_document(spec, tmp_path)["failure_kind"] == "artifact_changed"
    def fail(*args):
        raise RuntimeError("private diagnostic")
    monkeypatch.setattr(documents, "_render_pdf", fail)
    spec["document_revision"] = documents.file_revision(path.stat())
    result = documents.inspect_document(spec, tmp_path)
    assert result["failure_kind"] == "page_render_failed" and "private" not in str(result)


def test_office_conversion_isolated_with_synthetic_export(tmp_path, monkeypatch):
    targets = [office_file(tmp_path, suffix) for suffix in (".docx", ".pptx")]
    dirs = [tmp_path / str(i) for i in range(2)]
    for directory in dirs:
        directory.mkdir()
    ready = Barrier(2, timeout=10)
    def export(command, *, cwd, **kwargs):
        assert cwd == Path(command[-1]).parent and (cwd / "profile").as_uri() in command[1]
        assert Path(command[-1]).read_bytes() == targets[int(cwd.name)].read_bytes()
        ready.wait()
        (cwd / "source.pdf").write_bytes(pdf(cwd.name, 1))
    monkeypatch.setattr(documents.subprocess, "run", export)
    def convert(i):
        return documents._convert(targets[i].read_bytes(), targets[i].suffix, dirs[i], Path("synthetic"))
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(convert, range(2))) == [pdf("0", 1), pdf("1", 1)]


def test_six_owned_renderers_and_one_cancelled_sibling(tmp_path, monkeypatch):
    tool = verification.ProjectInspectCapability(None)
    original = verification.start_owned_process
    barrier = Barrier(7, timeout=25)
    sources = [CancellationSource() for _ in range(7)]
    directories = set()
    def start(command, **kwargs):
        spec = Path(command[-1])
        directories.add(spec.parent)
        # Keep each worker alive until the other six own their job and spec.
        code = """import runpy,sys,time
from pathlib import Path
sys.argv=sys.argv[1:]
while not Path(sys.argv[1]).with_suffix('.ready').exists(): time.sleep(.02)
runpy.run_path(sys.argv[0],run_name='__main__')"""
        worker = original([*command[:-2], "-c", code, *command[-2:]], **kwargs)
        try:
            barrier.wait()
            if json.loads(spec.read_text())["project_path"].endswith("6.pdf"):
                sources[6].cancel()
            else:
                spec.with_suffix(".ready").touch()
        except BaseException:
            worker.close()
            raise
        return worker
    monkeypatch.setattr(verification, "start_owned_process", start)
    def render(i):
        path = tmp_path / f"{i}.pdf"
        path.write_bytes(pdf(str(i)))
        return invoke(tool, tmp_path, dict(kind="document", project_path=str(path)), i, sources[i])
    with ThreadPoolExecutor(7) as pool:
        results = list(pool.map(render, range(7)))
    assert len(directories) == 7 and all(not p.exists() for p in directories)
    assert results[-1].error.code.value == "cancelled" and not tool.take_images("call-6")
    digests = set()
    for i, result in enumerate(results[:-1]):
        output = result.output
        assert result.call_id == f"call-{i}" and output["passed"] and output["owned_processes_released"]
        assert output["artifact_sha256"] == sha256(pdf(str(i))).hexdigest()
        images = tool.take_images(result.call_id)
        assert sha256(images[output["screenshot_path"]]).hexdigest() == output["screenshot_sha256"]
        digests.add(output["screenshot_sha256"])
    assert len(digests) == 6


def test_existing_preview_has_unconfirmed_ownership(inspector):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    class Existing(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>External preview</title>")
    with HTTPServer(("127.0.0.1", 0), Existing) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            args = dict(kind="browser", project_path=str(project), capture_screenshots=False,
                        url=f"http://127.0.0.1:{server.server_port}/")
            model.responses = iter([call("project.inspect", args), ModelResponse.text("Only URL checked.")])
            result = run()
            check, = result.completion.verification.inspections
            assert check.automated == "passed" and check.screenshots_excluded
            assert check.preview_ownership == "external_unconfirmed"
            assert result.completion.verification.has_limitations and thread.is_alive()
        finally:
            server.shutdown()
            thread.join()


def test_legacy_browser_replay_before_page_selection(tmp_path):
    from app.inference.openai_tools import responses_input
    from app.inference.protocol import ModelCapabilityCall, ModelCapabilityDefinition
    from tests.test_openai_replay import evidence, history_for
    from tests.test_openai_tools import function
    args = verification.ProjectInspectionArguments(**preview(tmp_path)).model_dump(mode="json")
    args.pop("pages")
    definition = ModelCapabilityDefinition(name="project.inspect", description="Inspect",
        input_schema=verification.ProjectInspectionArguments.model_json_schema())
    raw = function(definition, args)
    old = ModelCapabilityCall(provider_call_id="call_exact_1", capability=definition.name, arguments=args)
    assert responses_input(history_for(evidence([raw]), (old,)), (definition,))[0] == raw


def test_maximum_page_batch_is_still_only_partial(tmp_path):
    path = tmp_path / "long.pdf"
    path.write_bytes(pdf(count=16))
    tool = verification.ProjectInspectCapability(None)
    output = invoke(tool, tmp_path, dict(kind="document", project_path=str(path), pages=[2, 4, 6, 8, 16])).output
    assert output["page_count"] == 16 and output["render_coverage"] == "partial"
    assert len(tool.take_images("call-0")) == 5


def test_no_export_cannot_reuse_project_pdf(tmp_path, monkeypatch):
    path = office_file(tmp_path, ".docx")
    path.with_suffix(".pdf").write_bytes(pdf())
    scratch = tmp_path / "isolated"
    scratch.mkdir()
    monkeypatch.setattr(documents.subprocess, "run", lambda *args, **kwargs: None)
    spec = dict(project_path=str(path), document_revision=documents.file_revision(path.stat()),
                office_engine="synthetic")
    output = documents.inspect_document(spec, scratch)
    assert output["structure_reopened"] and output["failure_kind"] == "office_conversion_failed"
    assert not output["inspection_complete"] and "inspection_pixels" not in output


def test_external_office_reference_never_launches_converter(tmp_path, monkeypatch):
    from zipfile import ZipFile
    path = office_file(tmp_path, ".docx")
    with ZipFile(path, "a") as package:
        package.writestr("word/_rels/links.xml.rels", '<Relationships><Relationship TargetMode="External" '
                         'Target="https://example.invalid"/></Relationships>')
    monkeypatch.setattr(documents.subprocess, "run", lambda *a, **k: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError):
        documents._convert(path.read_bytes(), ".docx", tmp_path, Path("synthetic"))


def test_no_pixel_assertions_when_capture_excluded(tmp_path):
    steps = [dict(action="checkpoint", label="before", target="canvas"),
             dict(action="checkpoint", label="after", target="canvas", reference="before", expectation="pixels_changed")]
    with pytest.raises(ValueError, match="require screenshots"):
        verification.ProjectInspectionArguments(**preview(tmp_path), capture_screenshots=False, steps=steps)


@pytest.mark.parametrize("suffix", [".docx", ".pptx"])
def test_office_export_handoff_render_and_revision(tmp_path, monkeypatch, suffix):
    import sys
    tool = verification.ProjectInspectCapability(None)
    path = office_file(tmp_path, suffix)
    worker = verification.run_worker
    monkeypatch.setattr(verification, "_office_engine", lambda _: Path(sys.executable))
    def synthetic_export(command, **kwargs):
        # Only the external application is simulated. Reopen, input checks,
        # isolated paths, actual Qt rendering and image transfer run normally.
        code = """import runpy,sys
from pathlib import Path
from app.runtime import document_inspection as module
from reportlab.pdfgen.canvas import Canvas
def export(command, *, cwd, **kwargs):
    source = Path(command[-1])
    assert source.is_file() and source.parent == cwd
    doc = Canvas(str(source.with_suffix('.pdf')))
    doc.drawString(40, 100, 'Simulated export')
    doc.save()
module.subprocess.run = export
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0],run_name='__main__')"""
        return worker([*command[:-2], "-c", code, *command[-2:]], **kwargs)
    monkeypatch.setattr(verification, "run_worker", synthetic_export)
    output = invoke(tool, tmp_path, dict(kind="document", project_path=str(path))).output
    assert output["passed"] and output["page_count"] == 1, output
    assert output["structure_reopened"] and output["page_number"] == 1
    assert output["artifact_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert output["visual_verification_status"] == "requires_review"
    assert output["screenshot_path"] in tool.take_images("call-0")
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("name,expected", [("existing.pdf", "pdf_viewer_unavailable"), ("", "preview_directory_listing")])
def test_browser_does_not_review_pdf_shell_or_directory(tmp_path, name, expected):
    (tmp_path / "existing.pdf").write_bytes(pdf())
    tool = verification.ProjectInspectCapability(None)
    result = invoke(tool, tmp_path, preview(tmp_path, name))
    assert result.output["failure_kind"] == expected, result.output
    assert not result.output["inspection_complete"] and not tool.take_images("call-0")


def test_owned_preview_child_and_revision(inspector):
    _, model, _, _, run, _, _, _, _, project = inspector(real=True)
    file = project / "index.html"
    file.write_text("<title>Old</title>")
    def request():
        args = preview(project)
        args["server_arguments"] = ["-c", "import subprocess,sys;subprocess.run([sys.executable,*sys.argv[1:]])",
                                    *args["server_arguments"]]
        return args
    def changed(messages):
        file.write_text("<title>New</title>")
        return call("project.inspect", request(), "updated")
    model.responses = iter([call("project.inspect", request()), changed, ModelResponse.text("Rechecked.")])
    result = run()
    first, last = result.completion.verification.inspections
    assert last.automated == first.automated == "passed"
    assert first.stale and not last.stale and last.artifact_sha256 == sha256(file.read_bytes()).hexdigest()
    assert list(result.inspection_evidence.values())[0]["stale"]


def test_six_browser_runs_share_executor_and_keep_their_own_receipts(tmp_path, monkeypatch):
    from app.agent.bootstrap import build_agent_runtime
    from app.orchestration.store import command_identity
    from app.settings.agent import AgentFeatureConfig
    from tests.test_t3_inspection_followthrough import SnapshotReplay

    rendezvous = Barrier(6, timeout=25)
    original = verification.run_worker
    def overlap(command, **kwargs):
        rendezvous.wait()
        return original(command, **kwargs)
    monkeypatch.setattr(verification, "run_worker", overlap)
    sessions, run_ids, calls, servers, screenshots = [], set(), set(), set(), set()
    try:
        for i in range(6):
            project = tmp_path / str(i)
            project.mkdir()
            html = f"<title>page{i}</title><h1>preview {i}</h1>"
            if i == 3:
                html += "<script>console.error('synthetic'); throw new Error('test')</script>"
            (project / "index.html").write_bytes(html.encode())
            args = dict(preview(project), steps=[dict(action="text", target="h1", value=f"preview {i}")])
            model = SnapshotReplay([call("project.inspect", args), ModelResponse.text(f"Observed {i}")])
            model.supports_native_attachment_tools = True
            runtime = build_agent_runtime(model, config=AgentFeatureConfig(
                filesystem_stat_enabled=True, project_inspect_enabled=True), portable_root=tmp_path,
                state_directory=tmp_path / "state", workstation_agent=sessions[0] if sessions else None)
            sessions.append(runtime)
            runtime.set_tool_approval_required(False)
        def run(i):
            return sessions[i].run([{"role": "user", "content": "Inspect this fixture."}],
                                   session_id=f"chat-{i}", turn_id="turn-1", portable_root=tmp_path,
                                   allowed_read_roots=(tmp_path,))
        with ThreadPoolExecutor(6) as pool:
            outcomes = list(pool.map(run, range(6)))
        for i, outcome in enumerate(outcomes):
            assert sessions[i].executor is sessions[0].executor
            store = sessions[i]._read_run_store(f"chat-{i}", "turn-1")
            assert store.record.command_id == command_identity(f"chat-{i}", "turn-1")
            run_ids.add(store.record.run_id)
            assert outcome.status == AgentRunStatus.COMPLETED
            receipt, = outcome.settled_calls
            output = receipt.result.output
            assert output["title"] == f"page{i}" and output["checks"][0]["passed"]
            assert output["entry_sha256"] == sha256((tmp_path / str(i) / "index.html").read_bytes()).hexdigest()
            assert output["owned_processes_released"] and output["passed"] == (i != 3)
            if i == 3:
                assert {"console_error", "page_error"} <= {p["kind"] for p in output["problems"]}
            assert outcome.inspection_deliveries == {output["screenshot_path"]: output["screenshot_sha256"]}
            assert store.record.result.inspection_deliveries == outcome.inspection_deliveries
            assert outcome.completion.verification.has_unresolved_findings == (i == 3)
            calls.add(receipt.result.call_id)
            servers.add(output["preview_pid"])
            screenshots.add(output["screenshot_sha256"])
        assert len(run_ids) == len(calls) == len(servers) == len(screenshots) == 6
    finally:
        for runtime in reversed(sessions):
            runtime.shutdown()


def preview(root, name="index.html", port=None):
    if not port:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    return dict(kind="browser", project_path=str(root), url=f"http://127.0.0.1:{port}/" + quote(name),
                server_executable="python", server_arguments=["-m", "http.server", str(port), "--bind", "127.0.0.1"])


def test_wrong_listener_never_receives_navigation(tmp_path):
    visits = []
    class Unrelated(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            self.send_response(200)
            self.end_headers()
    with HTTPServer(("127.0.0.1", 0), Unrelated) as other:
        runner = Thread(target=other.serve_forever)
        runner.start()
        try:
            args = preview(tmp_path, port=other.server_port)
            output = invoke(verification.ProjectInspectCapability(None), tmp_path, args).output
            assert not output["passed"] and output["failure_kind"] == "preview_port_in_use"
            assert not visits and runner.is_alive()
        finally:
            other.shutdown()
            runner.join()


@pytest.mark.parametrize("case", ["missing", "wrong_root", "startup", "stale"])
def test_failed_preview_never_delivers_an_error_page(tmp_path, case):
    actual = tmp_path / "subfolder"
    actual.mkdir()
    (actual / "index.html").write_text("<title>Expected</title>")
    args = preview(tmp_path, "missing.pdf" if case == "missing" else "index.html")
    if case == "startup":
        args["server_arguments"] = ["-c", "raise SystemExit(2)"]
    if case == "stale":
        args.pop("server_executable")
        args.pop("server_arguments")
    tool = verification.ProjectInspectCapability(None)
    output = invoke(tool, tmp_path, args).output
    assert not output["inspection_complete"] and not output["passed"] and not tool.take_images("call-0")
    if case in {"missing", "wrong_root"}:
        assert output["http_status"] == 404 and output["failure_kind"] == "preview_http_error"
    else:
        expected = "preview_navigation_failed" if case == "stale" else "preview_startup_failed"
        assert output["failure_kind"] == expected, output


def test_parallel_canvas_zoom_reverse_reset_and_obstruction(tmp_path):
    tool = verification.ProjectInspectCapability(None)
    def inspect(i):
        project = tmp_path / f"case {i}"
        project.mkdir()
        name = "démo #1.html"
        html = """<!doctype html><meta charset=utf-8><title>caseINDEX</title><style>
          body {margin:0} canvas {display:block} #overlay {position:absolute;inset:0;width:300px;height:200px}
          </style><canvas width=300 height=200></canvas><button>Reset</button><output></output>
          OVERLAY<script>
          const c=document.querySelector("canvas"), ctx=c.getContext("2d"); let zoom=1;
          function draw(){ctx.clearRect(0,0,300,200);ctx.fillRect(10,10,zoom*50,zoom*50);
            document.querySelector("output").textContent=String(zoom)}
          document.querySelector("button").onclick=()=>{zoom=1;draw()};
          c.addEventListener("wheel",e=>{e.preventDefault(); if(INDEX!==1) zoom-=Math.sign(e.deltaY);draw()});
          draw();</script>""".replace("INDEX", str(i)).replace("OVERLAY", "<div id=overlay></div>" if i == 2 else "")
        (project / name).write_bytes(html.encode())
        def shot(label, expect="observe"):
            return dict(action="checkpoint", target="canvas", label=label, expectation=expect,
                        reference="start" if expect != "observe" else "")
        wheel = dict(action="wheel", target="canvas", amount=-100, timeout_ms=700)
        steps = [shot("start"), wheel, shot("zoom", "pixels_changed"), dict(action="text", target="output", value="2")]
        if not i:
            steps += [dict(wheel, amount=100), shot("reverse", "pixels_same"), wheel,
                      dict(action="click", target="button"), shot("reset", "pixels_same")]
        args = dict(preview(project, name), steps=steps)
        result = invoke(tool, project, args, i)
        assert result.success, result.error
        output = result.output
        assert output["inspection_complete"] and output["title"] == f"case{i}", output
        assert output["entry_sha256"] == sha256(html.encode()).hexdigest()
        assert output["preview_ownership"] == "inspection" and output["http_status"] == 200
        assert output["passed"] == (i == 0), output["checks"]
        assert output["checks"][1]["passed"] == (i != 2)
        assert output["checks"][2]["passed"] == (i == 0)
        if i == 2:
            assert output["checks"][1]["failure_kind"] == "target_obstructed"
        assert not any(c["scroll"]["y"] for c in output["checkpoints"])
        images = tool.take_images(result.call_id)
        for shot in [*output["checkpoints"], output]:
            assert sha256(images[shot["screenshot_path"]]).hexdigest() == shot["screenshot_sha256"]
        return output["preview_pid"]
    with ThreadPoolExecutor(3) as pool:
        assert len(set(pool.map(inspect, range(3)))) == 3


def test_browser_cancel_releases_only_owned_listener(tmp_path, monkeypatch):
    from time import monotonic, sleep
    from app.runtime.preview_listener import _listeners
    args = preview(tmp_path)
    port = int(args["server_arguments"][2])
    (tmp_path / "index.html").write_text("<title>Wait</title>")
    args["steps"] = [dict(action="wait", timeout_ms=15000)]
    tool = verification.ProjectInspectCapability(None)
    source = CancellationSource()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(invoke, tool, tmp_path, args, 0, source)
        deadline = monotonic() + 12
        while not _listeners(port) and monotonic() < deadline:
            sleep(.05)
        assert _listeners(port)
        source.cancel()
        assert future.result().error.code.value == "cancelled"
    assert not _listeners(port) and not tool.take_images("call-0")
    assert not list(scratch.iterdir())
