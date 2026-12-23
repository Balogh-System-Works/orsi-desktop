"""Synthetic Office preview fixtures. The live test uses only an already provisioned engine."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from zipfile import ZipFile

import pytest

from app.capabilities import project_verification as verification
from app.runtime import document_inspection as documents, office_preview as office
from app.runtime.cancellation import CancellationSource
from tests.test_artifact_verification import invoke, office_file
from tests.test_t3_inspection_followthrough import image_messages, inspector
from tests.test_t3_orchestration import call


def workbook(path, marker, value, formula="=B2*12"):
    from openpyxl import Workbook

    doc = Workbook()
    sheet = doc.active
    sheet.column_dimensions["A"].width = 28
    sheet.append([marker])
    sheet.append(["Quantity", value])
    sheet.append(["Amount", formula])
    sheet.append(["Total", "=SUM(B3:B3)"])
    sheet.append(["Level", '=IF(B4>400,"High","Low")'])
    sheet.column_dimensions["B"].width = 18
    doc.save(path)
    # Force stale nonempty caches, including the dependent sum.
    with ZipFile(path) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    name = "xl/worksheets/sheet1.xml"
    parts[name] = parts[name].replace(b"</f><v></v>", b"</f><v>-999</v>")
    assert parts[name].count(b"-999") == 3
    with ZipFile(path, "w") as target:
        for name, data in parts.items():
            target.writestr(name, data)
    return path


def test_six_live_office_previews(tmp_path, monkeypatch):
    from docx import Document
    from pptx import Presentation
    from pptx.util import Inches
    from pypdf import PdfReader

    engine = office.local_engine(verification._APPLICATION_ROOT)
    if not engine:
        pytest.skip("Optional pinned LibreOffice image is not installed")
    paths = []
    for i in range(6):
        folder = tmp_path / str(i)
        folder.mkdir()
        marker = f"LAB7{i}"
        path = folder / ("Résumé 旅" + (".docx", ".pptx", ".xlsx")[i % 3])
        if i % 3 == 0:
            doc = Document()
            doc.add_paragraph(marker)
            doc.add_page_break()
            doc.add_paragraph("Second page")
            doc.save(path)
        elif i % 3 == 1:
            deck = Presentation()
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text = marker
            deck.save(path)
        else:
            workbook(path, marker, 30 if i == 2 else 42)
        paths.append(path)
    hashes = [sha256(p.read_bytes()).hexdigest() for p in paths]
    directories, printed = set(), {}
    worker = verification.run_worker
    ready = Barrier(6, timeout=30)

    def capture(command, **kwargs):
        import json
        spec = Path(command[-1])
        request = json.loads(spec.read_text(encoding="utf-8"))
        assert Path(request["office_engine"]) == engine
        assert kwargs["job_memory_bytes"] == 1024**3
        i = paths.index(Path(request["project_path"]))
        directories.add(spec.parent)
        ready.wait()
        result = worker(command, **kwargs)
        pdf = spec.parent / "source.pdf"
        if pdf.is_file():
            printed[i] = PdfReader(str(pdf)).pages[0].extract_text()
        return result

    monkeypatch.setattr(verification, "run_worker", capture)
    tool = verification.ProjectInspectCapability(None)

    def render(i):
        return invoke(tool, tmp_path, dict(kind="document", project_path=str(paths[i]), timeout_seconds=60), i)

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(render, range(6)))
    assert len(directories) == 6 and all(not d.exists() for d in directories)
    screenshots = set()
    for i, result in enumerate(results):
        assert result.success, result.error
        output = result.output
        assert output["passed"] and output["owned_processes_released"], output
        assert output["conversion_version"] == office.VERSION
        assert output["page_count"] == (2 if i % 3 == 0 else 1)
        assert hashes[i] == output["artifact_sha256"] == sha256(paths[i].read_bytes()).hexdigest()
        assert [j for j in range(6) if f"LAB7{j}" in printed[i]] == [i]
        images = tool.take_images(result.call_id)
        screenshots.add(sha256(images[output["screenshot_path"]]).hexdigest())
        if i % 3 == 2:
            assert output["spreadsheet_recalculation"] == "forced_on_load"
            assert output["formula_results_verified"] is False
            total, level = ("360", "Low") if i == 2 else ("504", "High")
            assert "-999" not in printed[i] and printed[i].count(total) == 2 and level in printed[i]
    assert len(screenshots) == 6


def test_live_workbook_delivery(inspector):
    from app.inference.protocol import ModelResponse

    if not office.local_engine(verification._APPLICATION_ROOT):
        pytest.skip("Optional pinned LibreOffice image is not installed")
    _, model, tool, _, run, approvals, _, _, _, project = inspector(real=True)
    path = workbook(project / "forecast.xlsx", "Forecast", 30)
    args = dict(kind="document", project_path=str(path), pages=[1], timeout_seconds=60)
    model.responses = iter([call("project.inspect", args), ModelResponse.text("Print page delivered.")])
    result = run()
    receipt = result.settled_calls[0].result
    assert len(approvals) == 1 and receipt.success and receipt.output["passed"]
    assert "application-local LibreOffice" in model.requests[0][0][0]["content"]
    assert receipt.output["formula_results_verified"] is False
    assert not tool.take_images(receipt.call_id)
    assert image_messages(model.requests[-1][0])[-1]["content"][1]["text"] == "Page 1 of 1"
    entry, = result.completion.verification.inspections
    assert entry.regions[0].delivered and entry.assessed_pages == 0
    assert "base64" not in result.model_dump_json()


def test_live_cancel_during_conversion(tmp_path, monkeypatch):
    import ctypes
    from time import monotonic, sleep
    from app.runtime.owned_process import _JobProcessIds

    if not office.local_engine(verification._APPLICATION_ROOT):
        pytest.skip("Optional pinned LibreOffice image is not installed")
    path = office_file(tmp_path, ".docx")
    source = CancellationSource()
    original = verification.start_owned_process
    scratch = []

    def cancel_after_launch(command, **kwargs):
        scratch.append(Path(command[-1]).parent)
        process = original(command, **kwargs)
        try:
            deadline = monotonic() + 15
            while process.poll() is None and monotonic() < deadline:
                members = _JobProcessIds()
                assert process._api.QueryInformationJobObject(
                    process._release.job, 3, ctypes.byref(members), ctypes.sizeof(members), None)
                # The inspection Python, launcher and engine are all live.
                if members.count >= 3:
                    source.cancel()
                    break
                sleep(0.01)
            return process
        except BaseException:
            process.close()
            raise

    monkeypatch.setattr(verification, "start_owned_process", cancel_after_launch)
    tool = verification.ProjectInspectCapability(None)
    result = invoke(tool, tmp_path, dict(kind="document", project_path=str(path)), source=source)
    assert result.error.code.value == "cancelled" and not tool.take_images(result.call_id)
    assert len(scratch) == 1 and not scratch[0].exists()


def test_pinned_engine_precedence_and_no_path_search(tmp_path, monkeypatch):
    engine = office.engine_path(tmp_path)
    engine.parent.mkdir(parents=True)
    engine.write_bytes(b"fixture")
    monkeypatch.setattr(verification, "_APPLICATION_ROOT", tmp_path)
    monkeypatch.setattr(office, "_PROGRAM_HASHES", {"soffice.com": sha256(b"fixture").hexdigest()})
    installed = tmp_path / "LibreOffice/program/soffice.com"
    installed.parent.mkdir(parents=True)
    installed.touch()
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.setenv("PATH", str(installed.parent))
    for ext in (".docx", ".pptx", ".XLSX"):
        assert verification._office_engine(tmp_path / ("doc" + ext)) == engine
    assert verification._office_engine(tmp_path / "a.pdf") is None
    engine.write_bytes(b"tampered")
    assert verification._office_engine(tmp_path / "a.xlsx") is None
    assert verification._office_engine(tmp_path / "a.docx") == installed
    monkeypatch.delenv("ProgramFiles")
    assert verification._office_engine(tmp_path / "a.pptx") is None


def test_private_profile_environment(tmp_path, monkeypatch):
    import os
    from xml.etree import ElementTree
    monkeypatch.setenv("SAL_DISABLE_OPENCL", "0")
    monkeypatch.setenv("UNRELATED_SECRET", "synthetic")
    engine = office.engine_path(tmp_path)
    for i in range(2):
        folder = tmp_path / str(i)
        env = office.prepare_worker(folder, engine, spreadsheet=bool(i))
        assert env["SAL_DISABLE_OPENCL"] == "1" and "UNRELATED_SECRET" not in env
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert env["TEMP"] == env["APPDATA"] == env["USERPROFILE"] == str(folder / "home")
        profile = ElementTree.parse(folder / "profile/user/registrymodifications.xcu")
        settings = {n.get("{http://openoffice.org/2001/registry}name"): n.findtext("value")
                    for n in profile.iter("prop")}
        assert settings["DisableMacrosExecution"] == settings["DisableActiveContent"] == "true"
        assert settings.get("OOXMLRecalcMode") == ("0" if i else None)
        with pytest.raises(FileExistsError):
            office.prepare_worker(folder, engine, spreadsheet=True)
    assert os.environ["SAL_DISABLE_OPENCL"] == "0"


@pytest.mark.parametrize("formula,part", [
    ('=WEBSERVICE("https://example.invalid")', None),
    ('=_xlfn.IMAGE("https://example.invalid")', None),
    ("='[book.xlsx]Sheet1'!A1", None),
    ("=B2*12", "xl/connections.xml"),
    ("=B2*12", "xl/externalLinks/externalLink1.xml"),
    ("=B2*12", "xl/vbaProject.bin"),
])
def test_unsafe_workbook_never_launched(tmp_path, monkeypatch, formula, part):
    path = workbook(tmp_path / "input.xlsx", "Test", 4, formula)
    if part:
        with ZipFile(path, "a") as doc:
            doc.writestr(part, "<item/>")
    monkeypatch.setattr(documents.subprocess, "run", lambda *a, **k: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError):
        documents._convert(path.read_bytes(), ".xlsx", tmp_path, Path("synthetic"))


def test_workbook_without_local_engine_is_structure_only(tmp_path, monkeypatch):
    monkeypatch.setattr(verification, "local_engine", lambda root: None)
    path = workbook(tmp_path / "check.xlsx", "Test", 30)
    tool = verification.ProjectInspectCapability(None)
    output = invoke(tool, tmp_path, dict(kind="document", project_path=str(path))).output
    assert output["structure_reopened"] and not output["passed"]
    assert output["failure_kind"] == "office_renderer_unavailable"
    assert "spreadsheet_recalculation" not in output and not tool.take_images("call-0")


def test_office_limit_shared_and_cancellable(tmp_path, monkeypatch):
    from tests.test_artifact_verification import pdf
    path = office_file(tmp_path, ".docx")
    args = dict(kind="document", project_path=str(path))
    monkeypatch.setattr(verification, "_office_engine", lambda p: None if p.suffix == ".pdf" else path)
    ready = Barrier(7, timeout=15)
    release = Event()
    def hold(self, arguments, context, project, target, timeout):
        if project.suffix == ".pdf":
            return {"bypass": True}
        ready.wait()
        assert release.wait(15)
        return {"released": True}
    monkeypatch.setattr(verification.ProjectInspectCapability, "_inspect", hold)
    tools = [verification.ProjectInspectCapability(None) for _ in range(7)]
    with ThreadPoolExecutor(7) as pool:
        running = [pool.submit(invoke, tools[i], tmp_path, args, i) for i in range(6)]
        try:
            ready.wait()
            pending = CancellationSource()
            extra = pool.submit(invoke, tools[-1], tmp_path, args, 6, pending)
            assert not extra.done()
            report = tmp_path / "normal.pdf"
            report.write_bytes(pdf())
            assert invoke(tools[-1], tmp_path, dict(args, project_path=str(report)), 7).output["bypass"]
            pending.cancel()
            assert extra.result(timeout=3).error.code.value == "cancelled"
            assert invoke(tools[-1], tmp_path, dict(args, timeout_seconds=1), 8).output["failure_kind"] == "office_busy"
        finally:
            release.set()
        assert all(f.result().output["released"] for f in running)


def test_change_while_waiting_requires_approval(tmp_path, monkeypatch):
    path = office_file(tmp_path, ".docx")
    monkeypatch.setattr(verification, "_office_engine", lambda p: path)
    class ChangeDuringAcquire:
        released = False

        def acquire(self, timeout):
            path.write_bytes(b"replacement")
            return True

        def release(self):
            self.released = True

    slot = ChangeDuringAcquire()
    monkeypatch.setattr(verification, "_OFFICE_SLOTS", slot)
    monkeypatch.setattr(verification, "run_worker", lambda *a, **k: pytest.fail("unexpected launch"))
    result = invoke(verification.ProjectInspectCapability(None), tmp_path, dict(kind="document", project_path=str(path)))
    assert result.error.code.value == "permission_denied" and slot.released


def test_stale_pdf_in_worker_directory_is_never_used(tmp_path, monkeypatch):
    path = workbook(tmp_path / "input.xlsx", "Test", 4)
    output = tmp_path / "source.pdf"
    output.write_bytes(b"stale")
    monkeypatch.setattr(documents.subprocess, "run", lambda *a, **k: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError):
        documents._convert(path.read_bytes(), ".xlsx", tmp_path, Path("synthetic"))
    assert output.read_bytes() == b"stale"


def test_long_temp_uses_only_existing_short_local_state(tmp_path, monkeypatch):
    monkeypatch.setattr(office, "gettempdir", lambda: "x" * 250)
    assert office.short_scratch_parent(tmp_path) is None
    state = tmp_path / "state"
    state.mkdir()
    assert office.short_scratch_parent(tmp_path) == state
    monkeypatch.setattr(office, "gettempdir", lambda: "short")
    assert office.short_scratch_parent(tmp_path) is None
