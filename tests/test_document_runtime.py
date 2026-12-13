"""Synthetic round trips for the portable document libraries and approved shell."""

from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
import sys
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_document_pins_match_installed_runtime_and_public_lock():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = (ROOT / "requirements.txt").read_text().splitlines()
    lock = (ROOT / "packaging/public-runtime.lock").read_text().splitlines()
    for package in ("openpyxl", "python-docx", "python-pptx", "pypdf", "reportlab",
                    "et-xmlfile", "xlsxwriter"):
        pin = f"{package}=={version(package)}"
        assert sum(line.startswith(pin + " --hash=sha256:") for line in lock) == 1
        if package not in ("et-xmlfile", "xlsxwriter"):
            assert pin in requirements and pin in project["project"]["dependencies"]


def test_excel_copy(tmp_path):
    from openpyxl import Workbook, load_workbook

    source, copy = tmp_path / "source.xlsx", tmp_path / "copy.xlsx"
    book = Workbook()
    book.active.append(["Café", 7, "=B1*2"])
    book.save(source)
    original = source.read_bytes()
    book = load_workbook(source)
    assert book.active["B1"].value == 7
    book.active["B1"] = 9
    book.save(copy)
    assert list(load_workbook(copy).active.values) == [("Café", 9, "=B1*2")]
    assert source.read_bytes() == original


def test_word_copy(tmp_path):
    from docx import Document

    source, copy = tmp_path / "source.docx", tmp_path / "copy.docx"
    document = Document()
    document.add_heading("Résumé", 1)
    document.save(source)
    original = source.read_bytes()
    document = Document(source)
    assert document.paragraphs[0].text == "Résumé"
    document.add_paragraph("Approved")
    document.save(copy)
    assert [p.text for p in Document(copy).paragraphs] == ["Résumé", "Approved"]
    assert source.read_bytes() == original


def test_powerpoint_copy(tmp_path):
    from pptx import Presentation

    source, copy = tmp_path / "source.pptx", tmp_path / "copy.pptx"
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[0])
    slide.shapes.title.text = "Draft"
    deck.save(source)
    original = source.read_bytes()
    deck = Presentation(source)
    assert deck.slides[0].shapes.title.text == "Draft"
    deck.slides[0].shapes.title.text = "Révision"
    deck.save(copy)
    assert Presentation(copy).slides[0].shapes.title.text == "Révision"
    assert source.read_bytes() == original


def test_pdf_generation_split_and_merge_in_reverse_order(tmp_path):
    from pypdf import PdfReader, PdfWriter
    import reportlab
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.platypus import Table

    source = tmp_path / "source.pdf"
    font = Path(reportlab.__file__).parent / "fonts/VeraBd.ttf"
    pdfmetrics.registerFont(TTFont("VeraBold", str(font)))
    canvas = Canvas(str(source))
    canvas.setFont("VeraBold", 18)
    canvas.drawString(72, 750, "Résumé – café")
    table = Table([["Item", "Count"], ["Apples", "12"]])
    table.wrapOn(canvas, 400, 200)
    table.drawOn(canvas, 72, 620)
    canvas.rect(72, 560, 120, 25, fill=1)
    canvas.showPage()
    canvas.drawString(72, 750, "Appendix")
    canvas.save()
    original = source.read_bytes()
    reader = PdfReader(source)
    assert len(reader.pages) == 2
    first = reader.pages[0].extract_text()
    assert "Résumé – café" in first and "Apples" in first and "12" in first
    assert "Appendix" in reader.pages[1].extract_text()

    parts = []
    for index, page in enumerate(reader.pages):
        part = tmp_path / f"part-{index}.pdf"
        writer = PdfWriter()
        writer.add_page(page)
        writer.write(part)
        pages = PdfReader(part).pages
        assert len(pages) == 1 and pages[0].extract_text() == page.extract_text()
        parts.append(part)

    merged = tmp_path / "merged.pdf"
    writer = PdfWriter()
    for part in reversed(parts):
        writer.append(part)
    writer.write(merged)
    pages = PdfReader(merged).pages
    assert len(pages) == 2 and "Appendix" in pages[0].extract_text()
    assert pages[1].extract_text() == first
    assert source.read_bytes() == original


def test_pdf_form_copy(tmp_path):
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen.canvas import Canvas

    source, copy = tmp_path / "form.pdf", tmp_path / "filled.pdf"
    canvas = Canvas(str(source))
    canvas.acroForm.textfield(name="city", x=72, y=600)
    canvas.showPage()
    canvas.save()
    original = source.read_bytes()
    writer = PdfWriter(clone_from=source)
    writer.update_page_form_field_values(writer.pages[0], {"city": "Delft"}, auto_regenerate=False)
    writer.write(copy)
    assert PdfReader(copy).get_form_text_fields()["city"] == "Delft"
    assert source.read_bytes() == original


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shell")
def test_document_guidance_and_interpreter_require_approved_shell(tmp_path, monkeypatch):
    from app.capabilities.catalog import build_builtin_registry
    from app.capabilities.project_verification import _bundled_python
    from app.settings.agent import AgentFeatureConfig
    from tests.test_filesystem_read_text import context

    python = _bundled_python(desktop=True)
    if python is None:
        pytest.skip("Requires the portable runtime")
    monkeypatch.setenv("ORSI_APP_PYTHON", "untrusted.exe")
    flags = AgentFeatureConfig(filesystem_stat_enabled=True, shell_run_enabled=True)
    registry = build_builtin_registry(flags, application_root=tmp_path, state_directory=tmp_path)
    definition = next(d for d in registry.model_definitions() if d.name == "shell.run")
    for word in ("ORSI_APP_PYTHON", "openpyxl", "docx", "pptx", "reportlab", "pypdf"):
        assert word in definition.description
    assert str(python) not in definition.description
    restricted = flags.model_copy(update={"general_execution_enabled": False})
    assert "shell.run" not in build_builtin_registry(
        restricted, application_root=tmp_path, state_directory=tmp_path).names
    shell = registry.resolve("shell.run")
    args = {"workdir": str(tmp_path),
            "command": '& $env:ORSI_APP_PYTHON -I -B -c "import sys, openpyxl, docx, pptx, pypdf, '
                       'reportlab.pdfgen.canvas; print(sys.executable)"'}
    ctx = context(tmp_path)
    assert not shell.invoke(args, ctx).success
    parsed = shell.validate_arguments(args)
    approved = replace(ctx, authorized_resource=str(tmp_path),
                       authorized_resource_identity=shell.permission_resource_identity(parsed, ctx))
    result = shell.invoke(args, approved)
    assert result.success and result.output["command_succeeded"]
    assert Path(result.output["output"].strip()).samefile(python)


@pytest.mark.parametrize("mode", ["cloud", "local"])
def test_document_command_reaches_model_only_with_shell(tmp_path, monkeypatch, mode):
    from app.agent.bootstrap import build_agent_runtime
    from app.capabilities import project_verification
    from app.inference.protocol import ModelResponse
    from app.security.host_access import HostAccessPolicy
    from app.settings.agent import AgentFeatureConfig
    from tests.test_t3_orchestration import Replay, run_arguments

    for folder in ("runtime/python", "runtime/development-tools/python"):
        directory = tmp_path / folder
        directory.mkdir(parents=True)
        (directory / "python.exe").touch()
    monkeypatch.setattr(project_verification, "_APPLICATION_ROOT", tmp_path)
    model = Replay([ModelResponse.text("Ready."), ModelResponse.text("Ready.")])
    model.mode = mode
    flags = AgentFeatureConfig(filesystem_stat_enabled=True, shell_run_enabled=True)
    policy = HostAccessPolicy.portable_root(tmp_path)
    runtime = build_agent_runtime(model, config=flags, portable_root=tmp_path,
                                  state_directory=tmp_path / "state", host_access_policy=policy)
    try:
        messages = [{"role": "user", "content": "Prepare a quarterly report in Excel and PDF."}]
        runtime.run(messages, **run_arguments(tmp_path, tmp_path, policy))
        prompt = model.requests[0][0][0]["content"]
        assert '& $env:ORSI_APP_PYTHON -I -B -c "import openpyxl, docx, pptx, pypdf, reportlab"' in prompt
        if mode == "cloud":
            assert str(tmp_path).replace("\\", "\\\\") not in prompt
        runtime.run(messages, capability_names=("filesystem.stat",),
                    **run_arguments(tmp_path, tmp_path, policy, turn="turn-2"))
        assert "ORSI_APP_PYTHON" not in model.requests[-1][0][0]["content"]
    finally:
        runtime.shutdown()
