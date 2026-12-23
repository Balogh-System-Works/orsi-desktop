"""Live Windows acceptance check. Synthetic data, scripted provider, real workstation."""
import base64
import ctypes
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from ctypes import wintypes
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from threading import Barrier, Lock
from time import monotonic
from zipfile import ZipFile

import pytest

from app.agent.bootstrap import build_agent_runtime
from app.agent.contracts import AgentRunStatus
from app.capabilities import project_verification as verification
from app.inference.protocol import ModelResponse
from app.runtime import office_preview as office
from app.settings.agent import AgentFeatureConfig
from tests.test_t3_inspection_followthrough import SnapshotReplay, image_messages
from tests.test_t3_orchestration import call


# Same names in different roots. Each printed page must identify its own case.
TOPICS = (
    ("Service demand", "Review weekly intake before opening additional weekend shifts."),
    ("Dispatch coverage", "Confirm the early shift can cover the first two collection windows."),
    ("Route reliability", "Assign a backup carrier to routes with repeated delays."),
    ("Depot capacity", "Move overflow to the nearby depot when staging space runs low."),
    ("Returns handling", "Separate damaged goods from items ready for immediate resale."),
    ("Release decision", "Approve the next rota after the depot leads confirm staffing."),
)
WEEKS = ("Week 1", "Week 2", "Week 3", "Week 4")


def report(path, code, volume):
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.sections[0].header.paragraphs[0].text = f"{code}     /     FIELD OPERATIONS     •     APRIL"
    doc.sections[0].footer.paragraphs[0].text = "Service planning     /     Internal review     /     Synthetic data"
    for n, (topic, action) in enumerate(TOPICS, 1):
        if n > 1:
            doc.add_page_break()
        doc.add_heading(f"{n:02}    {topic}", 0)
        doc.add_paragraph(action, "Subtitle")
        doc.add_heading("Weekly workload", 1)
        doc.add_paragraph("Each site reports completed collections at the close of business on Friday. "
                          "The comparison includes weekday deliveries and excludes the Saturday pilot.")
        table = doc.add_table(rows=0, cols=4)
        table.style = "Light Shading Accent 1"
        for row in [("Period", "Planned", "Actual", "Variance")] + [
            (week, volume, volume + delta, f"{delta:+}") for week, delta in zip(WEEKS, (-3, n, 9, 4))
        ]:
            for cell, value in zip(table.add_row().cells, row):
                cell.text = str(value)
        doc.add_heading("Follow-up", 1)
        doc.add_paragraph(f"Confirm the week 2 variance of {n} collections with the shift lead.", "List Bullet")
        doc.add_paragraph("Record any exceptions in the handover log by Monday morning.", "List Bullet")
        doc.add_paragraph(f"Decision owner    /    {code}    •    Section {n} of 6", "Caption")
    doc.save(path)


def briefing(path, code, volume):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches, Pt

    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    navy = RGBColor.from_string("163450")
    teal = RGBColor.from_string("00796E")

    def label(x, y, width, text, size, color=navy):
        frame = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(width), Inches(.65)).text_frame
        frame.auto_size = None
        run = frame.paragraphs[0].add_run()
        run.text = text
        run.font.size, run.font.color.rgb = Pt(size), color
        run.font.name = "Arial"

    for n, (topic, action) in enumerate(TOPICS[:4], 1):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        label(.7, .4, 10, f"APRIL     /     {code}     /     OPERATIONS BRIEF", 15, teal)
        label(.7, 1, 11, topic, 36)
        label(.7, 2, 12, action, 19)
        label(.7, 3, 10, "Completed collections by week", 16, teal)
        # Native shapes avoid an embedded workbook in the slide package.
        for j, week in enumerate(WEEKS):
            count = volume + (j + 1) * n * 6
            y, width = 3.65 + j * .63, count / 24
            label(.7, y, 1.65, week, 16)
            bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(2.4), Inches(y + .06),
                                         Inches(width), Inches(.33))
            bar.fill.solid()
            bar.fill.fore_color.rgb = teal if j == 3 else navy
            bar.line.fill.background()
            label(2.5 + width, y, 1.3, str(count), 16)
        label(.7, 6.6, 11, f"Dispatch register     /     Synthetic data                                      {n} of 4", 14)
    deck.save(path)


def forecast(path, code, volume, *, formula_series=False):
    import xlsxwriter

    with xlsxwriter.Workbook(path, {"in_memory": True}) as book:
        title = book.add_format(dict(font_size=17, bold=True, font_color="white", bg_color="#163450"))
        band = book.add_format(dict(bold=True, font_color="white", bg_color="#00796E"))
        number = book.add_format(dict(font_size=13, bg_color="#E2F3F0", align="center"))
        detail = book.add_worksheet("Dispatch")
        plan = book.add_worksheet("Plan")
        for sheet, heading in [(detail, "Dispatch log"), (plan, "Capacity decision")]:
            sheet.set_landscape()
            sheet.fit_to_pages(1, 1)
            sheet.print_area("A1:F22")
            sheet.set_column("A:F", 18)
            sheet.set_default_row(20)
            sheet.set_row(0, 34)
            sheet.merge_range("A1:F1", f"  {code}    /    {heading}", title)
            sheet.merge_range("A22:F22", "  April operations    /    Weekly planning    /    Synthetic data", band)
        detail.write_row("A3", ["Week", "East", "West", "Total"], band)
        for i, week in enumerate(WEEKS, 4):
            detail.write_row(f"A{i}", [week, volume, 10 * i])
            if formula_series:
                # The plotted values and the cached chart points both start stale.
                detail.write_formula(f"B{i}", f"={volume - 5}+5", None, -999)
            detail.write_formula(f"D{i}", f"=SUM(B{i}:C{i})", number, -999)
        chart = book.add_chart({"type": "column"})
        for col in "BC":
            chart.add_series({"name": f"=Dispatch!${col}$3", "categories": "=Dispatch!$A$4:$A$7",
                              "values": f"=Dispatch!${col}$4:${col}$7"})
        chart.set_size({"width": 660, "height": 300})
        detail.insert_chart("A9", chart)
        plan.write_row("A3", ["Total loads", "Limit", "Decision"], band)
        plan.write_formula("A4", "=SUM(Dispatch!D4:D7)", number, -999)
        plan.write("B4", 620, number)
        plan.write_formula("C4", '=IF(A4>B4,"Expand","Hold")', number, -999)
        plan.merge_range("A7:F7", "  Operating rule", band)
        plan.merge_range("A8:F8", "Reserve an additional shift only if the combined load exceeds the monthly limit.")
        plan.merge_range("A10:F10", "Confirm capacity with both dispatch leads before publishing the weekend roster.")


def observe_conversions(monkeypatch, engine, stack):
    """Observe real engine lifetimes inside the six owned Windows jobs."""
    from app.runtime.owned_process import _JobProcessIds
    from pypdf import PdfReader

    start, worker = verification.start_owned_process, verification.run_worker
    query = ctypes.WinDLL("kernel32").QueryFullProcessImageNameW
    query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query.restype = wintypes.BOOL
    ready = Barrier(6, timeout=30)
    lock = Lock()
    handles, exports = {}, {}
    samples = []

    def sample(process):
        api = process._api
        members = _JobProcessIds()
        assert api.QueryInformationJobObject(process._release.job, 3, ctypes.byref(members),
                                             ctypes.sizeof(members), None)
        for pid in members.pids[:members.count]:
            handle = api.OpenProcess(0x101000, False, pid)
            if not handle:
                continue
            size = wintypes.DWORD(32768)
            name = ctypes.create_unicode_buffer(size.value)
            if query(handle, 0, name, ctypes.byref(size)) and Path(name.value) == engine.with_suffix(".bin"):
                with lock:
                    stack.callback(api.CloseHandle, handle)
                    handles[pid] = handle
                    if len(handles) == 6:
                        samples.append(all(api.WaitForSingleObject(h, 0) == 258 for h in handles.values()))
                return True
            api.CloseHandle(handle)
        return False

    def launch(command, **kwargs):
        process = start(command, **kwargs)
        poll = process.poll
        seen = False

        def observed_poll():
            nonlocal seen
            status = poll()
            if status is None and not samples and not seen:
                seen = sample(process)
            return status

        process.poll = observed_poll
        return process

    def capture(command, **kwargs):
        spec = Path(command[-1])
        request = json.loads(spec.read_text(encoding="utf-8"))
        assert Path(request["office_engine"]) == engine and kwargs["job_memory_bytes"] == 1024**3
        if request["pages"][0] == 1:
            ready.wait()
        started = monotonic()
        result = worker(command, **kwargs)
        elapsed = monotonic() - started
        pdf = spec.parent / "source.pdf"
        if pdf.is_file():
            pages = [page.extract_text() for page in PdfReader(str(pdf)).pages]
            exports[spec.parent] = (Path(request["project_path"]), pages, elapsed)
        return result

    monkeypatch.setattr(verification, "start_owned_process", launch)
    monkeypatch.setattr(verification, "run_worker", capture)
    return samples, exports, handles


def scripted_review(path, page, image_id, pixels, volume):
    # Check all eight columns against the independently known fixture values.
    # An OLE icon, stale cache, wrong series or a neighbouring case must fail.
    status, detail = "no_defect_seen", f"Synthetic assessment of page {page}."
    if path.suffix == ".xlsx" and page == 1:
        from PIL import Image

        with Image.open(BytesIO(pixels)) as image:
            heights = []
            for i, x in enumerate((.177, .215, .287, .324, .395, .433, .505, .542)):
                column = [image.getpixel((round(image.width * x), y))[:3]
                          for y in range(round(image.height * .4), round(image.height * .72))]
                heights.append(sum((b - r if i % 2 == 0 else r - b) > 45 for r, _, b in column))
        expected = [n for west in (40, 50, 60, 70) for n in (volume, west)]
        scale = max(heights) / max(expected)
        if scale < 1 or any(abs(h - n * scale) > 4 for h, n in zip(heights, expected)):
            status, detail = "defect", f"Dispatch chart column heights disagree with the source: {heights}."
        else:
            detail = "The four pairs of East and West columns have the expected relative heights."
    return call("project.assess", dict(image_id=image_id, status=status, detail=detail), f"review-{page}")


def requests_for(path, count, volume):
    def review(index, page):
        def respond(messages):
            image, = image_messages(messages)
            parts = image["content"]
            output = next(m["result"]["output"] for m in reversed(messages)
                          if m["role"] == "capability" and m["result"]["capability"] == "project.inspect")
            shots = [*output["checkpoints"], output]
            assert len(parts) == 1 + 2 * len(shots)
            shot = shots[index]
            assert shot["page_number"] == page
            assert parts[1 + index * 2]["text"] == f"Page {page} of {count}"
            data = parts[2 + index * 2]["image_url"]["url"]
            pixels = base64.b64decode(data.removeprefix("data:image/png;base64,"), validate=True)
            assert sha256(pixels).hexdigest() == shot["screenshot_sha256"]
            return scripted_review(path, page, shot["screenshot_path"], pixels, volume)
        return respond

    for first in range(1, count + 1, 5):
        pages = list(range(first, min(first + 5, count + 1)))
        args = dict(kind="document", project_path=str(path), pages=pages, timeout_seconds=60,
                    width=1440, height=1080)
        yield call("project.inspect", args, f"inspect-{first}")
        for index, page in enumerate(pages):
            yield review(index, page)
    yield ModelResponse.text("Finished the synthetic page checks.")


def check_run(runtime, result, path, count, before, approvals, session, exports):
    assert result.status == AgentRunStatus.COMPLETED, [
        (c.call.capability, c.result.success, (c.result.output or {}).get("failure_kind"))
        for c in result.settled_calls]
    checks = [c.result for c in result.settled_calls if c.call.capability == "project.inspect"]
    assert len(checks) == (count + 4) // 5
    assert [a.call_id for a in approvals] == [r.call_id for r in checks]
    assert all(Path(a.resource) == path and "LibreOffice" in a.approval_preview for a in approvals)
    assert before == sha256(path.read_bytes()).hexdigest()
    deliveries = {}
    for receipt in checks:
        assert receipt.success, receipt.error
        out = receipt.output
        assert out["passed"] and out["owned_processes_released"] and out["structure_reopened"], out
        assert out["artifact_sha256"] == before and out["page_count"] == count
        assert out["conversion_version"] == office.VERSION and out["renderer"] == "Qt PDF"
        assert out["render_coverage"] == ("partial" if count > 5 else "all")
        if path.suffix == ".xlsx":
            assert out["spreadsheet_recalculation"] == "forced_on_load"
            assert out["formula_results_verified"] is False
            assert out["spreadsheet_charts"] == {"static_previews": 1, "unsupported": 0}
        for shot in [*out["checkpoints"], out]:
            deliveries[shot["screenshot_path"]] = shot["screenshot_sha256"]
        assert not runtime.registry.resolve("project.inspect").take_images(receipt.call_id)
    summary = result.completion.verification
    regions = [region for entry in summary.inspections for region in entry.regions]
    assert [region.page_number for region in regions] == list(range(1, count + 1))
    if path.suffix == ".xlsx":
        dispatch, = [pages[0] for source, pages, _ in exports.values() if source == path]
        # East and West should each appear in both the table and the chart legend.
        assert dispatch.count("East") == dispatch.count("West") == 2
        assert all(dispatch.count(name) == 2 for name in WEEKS)
    assert all(r.delivered for r in regions)
    assert [r.model_assessment for r in regions] == ["no_defect_seen"] * count
    assert all(e.assessed_pages == count and e.automated == "passed" for e in summary.inspections)
    assert not summary.has_unresolved_findings
    assert not summary.has_limitations
    record = runtime._read_run_store(session, "turn-1").record
    assert record.result.inspection_deliveries == result.inspection_deliveries == deliveries
    assert record.result.completion.verification == summary
    assert "base64" not in record.model_dump_json()
    return record.run_id, deliveries


@pytest.mark.parametrize("workbooks", [False, True], ids=["mixed", "six-workbooks"])
def test_six_live_office_sessions(tmp_path, monkeypatch, workbooks):
    from app.runtime.owned_process import _api

    engine = office.local_engine(verification._APPLICATION_ROOT)
    if not engine:
        pytest.skip("Requires the application-local Windows LibreOffice image")
    sessions, cases = [], {}
    with ExitStack() as stack:
        samples, exports, handles = observe_conversions(monkeypatch, engine, stack)
        for i in range(6):
            project = tmp_path / str(i)
            project.mkdir()
            suffix, make, count = [(".docx", report, 6), (".pptx", briefing, 4), (".xlsx", forecast, 2)][i % 3]
            path = project / ("Résumé avril" + suffix)
            code, volume = f"HUB7{i}", 90 if i < 3 else 120
            if workbooks:
                suffix, count, volume = ".xlsx", 2, 75 + i * 10
                path = path.with_suffix(suffix)
                forecast(path, code, volume, formula_series=True)
            else:
                make(path, code, volume)
            if suffix == ".xlsx":
                with ZipFile(path) as book:
                    stale = [book.read(f"xl/worksheets/sheet{n}.xml").count(b"<v>-999</v>") for n in (1, 2)]
                    assert stale == [8 if workbooks else 4, 2]
                    if workbooks:
                        assert book.read("xl/charts/chart1.xml").count(b"<c:v>-999</c:v>") == 4
            model = SnapshotReplay(requests_for(path, count, volume))
            model.supports_native_attachment_tools = True
            runtime = build_agent_runtime(model, config=AgentFeatureConfig(
                filesystem_stat_enabled=True, project_inspect_enabled=True), portable_root=tmp_path,
                state_directory=tmp_path / "state", workstation_agent=sessions[0] if sessions else None)
            stack.callback(runtime.shutdown)
            sessions.append(runtime)
            assert runtime.executor is sessions[0].executor
            cases[path] = (code, volume, count, sha256(path.read_bytes()).hexdigest())

        def run(item):
            runtime, path = item
            code, _, count, before = cases[path]
            approvals = []

            def approve(record):
                approvals.append(record)
                allow = record.capability == "project.inspect" and record.resource == str(path)
                runtime.resolve_approval(record.approval_id, allow)

            runtime.set_approval_requester(approve)
            result = runtime.run([{"role": "user", "content": f"Check every printed page of {path.name}."}],
                                 session_id=code, turn_id="turn-1", portable_root=tmp_path,
                                 allowed_read_roots=(path.parent,))
            return runtime, result, path, count, before, approvals, code

        with ThreadPoolExecutor(6) as pool:
            runs = list(pool.map(run, zip(sessions, cases)))
        outcomes = [check_run(*run_data, exports) for run_data in runs]
        assert samples == [True], "Six distinct live soffice.bin processes were not observed together"
        assert all(_api().WaitForSingleObject(handle, 0) == 0 for handle in handles.values())
        total_pages = 12 if workbooks else 24
        assert len({identity for identity, _ in outcomes}) == 6
        assert len({key for _, images in outcomes for key in images}) == total_pages
        assert len({digest for _, images in outcomes for digest in images.values()}) == total_pages
        assert len(exports) == (6 if workbooks else 8) and all(not folder.exists() for folder in exports)
        for path, pages, elapsed in exports.values():
            code, volume, count, _ = cases[path]
            print(f"{code} {path.suffix} {count} pages, worker {elapsed:.2f}s")
            assert len(pages) == count
            for page in pages:
                assert [other for other, *_ in cases.values() if other in page] == [code]
            if path.suffix == ".xlsx":
                assert "-999" not in "".join(pages)
                for west in (40, 50, 60, 70):
                    assert str(volume + west) in pages[0]
                total = volume * 4 + 220
                assert str(total) in pages[1] and ("Expand" if total > 620 else "Hold") in pages[1]
            else:
                assert all(TOPICS[j][0] in page for j, page in enumerate(pages))
        print(f"Six sessions verified. {total_pages} images, all chart checks passed.")
