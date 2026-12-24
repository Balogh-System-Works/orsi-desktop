"""Large workbooks finish within the memory limit, and formula errors reach the user."""
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from app.capabilities import project_verification as verification
from app.conversation.attachment_processing import MAX_XML_BYTES, _OfficePackage
from app.runtime import document_inspection as documents, office_preview as office
from app.runtime.cancellation import CancellationToken
from app.runtime.spreadsheet_formulas import formula_results, has_formulas, numbers_stored_as_text
from tests.support.receipts import page, review
from tests.test_artifact_verification import invoke


def package(book):
    stream = BytesIO()
    book.save(stream)
    return _OfficePackage(stream, CancellationToken())


def shipments(path, rows, *, text):
    """The reported shape: CSV strings under SUM and AVERAGE, with a chart on the totals."""
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference

    book = Workbook()
    summary, data = book.active, book.create_sheet("Shipments")
    summary.title = "Summary"
    modes = "Road", "Rail", "Air", "Ocean"
    for i in range(rows):
        values = [i % 2000, i % 997 + .25, i % 1999 + .5, i % 9, 4, i % 2, 0]
        data.append([f"SHP{i:05d}", "2025-01-02", "Chicago", "Boston", modes[i % 4],
                     *(map(str, values) if text else values), "West", f"=H{i + 1}-G{i + 1}"])
    for i, mode in enumerate(modes, 1):
        summary.append([mode, f"=SUMIF(Shipments!E:E,A{i},Shipments!G:G)"])
    summary.append(["Average", f"=AVERAGE(Shipments!G1:G{rows})"])
    chart = BarChart()
    chart.add_data(Reference(summary, min_col=2, min_row=1, max_row=4))
    chart.set_categories(Reference(summary, min_col=1, min_row=1, max_row=4))
    summary.add_chart(chart, "D2")
    data.sheet_properties.pageSetUpPr.fitToPage = True
    data.page_setup.fitToHeight = 0
    book.save(path)
    return path


def test_errors_and_text_numbers_are_counted_by_cell():
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    for value in ("12.5", "-3", "007", "2025-01-02", "SHP1", 4, "#N/A"):
        sheet.append([value])
    plain = package(book)
    assert not has_formulas(plain) and numbers_stored_as_text(plain) == 2
    sheet["B1"], sheet["B2"], sheet["B3"], sheet["B4"] = "=A8/0", "=NA()", "=SUM(A1:A2)", "=1/0"
    original = package(book)
    parts = {name: original.zip.read(name) for name in original.names}
    name = "xl/worksheets/sheet1.xml"
    for cell, value in (("B1", "#DIV/0!"), ("B2", "#N/A"), ("B4", "<injected>")):
        before = f'<c r="{cell}"><f>'.encode()
        assert before in parts[name]
        start = parts[name].index(before)
        end = parts[name].index(b"</c>", start)
        kept = parts[name][start:end].replace(before, f'<c r="{cell}" t="e"><f>'.encode())
        kept = kept[:kept.index(b"</f>") + 4] + b"<v>" + value.replace("<", "&lt;").encode() + b"</v>"
        parts[name] = parts[name][:start] + kept + parts[name][end:]
    stream = BytesIO()
    with ZipFile(stream, "w") as target:
        for key, data in parts.items():
            target.writestr(key, data)
    errors, _ = formula_results(_OfficePackage(stream, CancellationToken()))
    # The typed #N/A in A7 is not a formula. Unknown file text never reaches the receipt.
    assert errors == {"count": 2, "ambiguous": 1, "types": {"#DIV/0!": 1, "#N/A": 1, "error": 1},
                      "cells": ["Sheet!B1 #DIV/0!", "Sheet!B2 #N/A", "Sheet!B4 error"]}


def recalculated(**sheets):
    """A package as Calc saves it: every formula has a stored result."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    kinds = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    book, links, stream = "", "", BytesIO()
    with ZipFile(stream, "w") as target:
        for i, (name, (state, body)) in enumerate(sheets.items()):
            book += f'<sheet name="{name}" sheetId="{i + 1}" state="{state}" r:id="r{i}"/>'
            links += f'<Relationship Id="r{i}" Type="{kinds}/worksheet" Target="s{i}.xml"/>'
            target.writestr(f"xl/s{i}.xml", f'<worksheet xmlns="{main}">{body}</worksheet>')
        target.writestr("xl/workbook.xml", f'<workbook xmlns="{main}" xmlns:r="{kinds}"><sheets>{book}</sheets></workbook>')
        target.writestr("xl/_rels/workbook.xml.rels", "<Relationships xmlns="
            f'"http://schemas.openxmlformats.org/package/2006/relationships">{links}</Relationships>')
    return _OfficePackage(stream, CancellationToken())


def cell(address, value, kind="n"):
    return f'<c r="{address}" t="{kind}"><f>X</f><v>{value}</v></c>'


def test_model_gets_totals_before_filled_columns():
    rows = "".join(f'<row r="{i}">{cell(f"C{i}", i / 4)}</row>' for i in range(1, 5001))
    _, values = formula_results(recalculated(
        Data=("visible", f"<sheetData>{rows}</sheetData>"),
        Summary=("visible", f'<sheetData><row r="1">{cell("B1", 5000)}{cell("C1", 1, "b")}</row></sheetData>')))
    assert values == {"formulas": 5002, "shown": 8, "cells": {"Summary!B1": 5000, "Summary!C1": True,
        "Data!C1": .25, "Data!C2": .5, "Data!C3": .75, "Data!C4998": 1249.5, "Data!C4999": 1249.75, "Data!C5000": 1250}}
    wide = "".join(cell(f"{column}1", 1) for column in map("A{}".format, "ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
    many = {f"S{i}": ("visible", f'<sheetData><row r="1">{wide}</row></sheetData>') for i in range(4)}
    assert formula_results(recalculated(**many))[1]["shown"] == 60


def test_hidden_cells_and_text_never_reach_the_model():
    body = ('<cols><col min="3" max="4" hidden="1"/><col min="5" max="5" width="0"/></cols><sheetData><row r="1">'
            + cell("A1", 1) + cell("B1", "private text", "str") + cell("C1", 91) + cell("D1", 92) + cell("E1", 93)
            + cell("F1", "NaN") + cell("G1", "", "str") + '<c r="H1"><v>94</v></c></row>'
            + f'<row r="2" hidden="true">{cell("A2", 95)}</row><row r="3" ht="0">{cell("A3", 96)}</row></sheetData>')
    secret = f'<sheetData><row r="1">{cell("A1", 97)}</row></sheetData>'
    _, values = formula_results(recalculated(Shown=("visible", body), Pay=("hidden", secret), Keys=("veryHidden", secret)))
    assert values == {"formulas": 11, "shown": 1, "cells": {"Shown!A1": 1}}


def test_approval_states_that_formula_results_may_leave(tmp_path):
    from types import SimpleNamespace

    tool = verification.ProjectInspectCapability(None)
    def preview(name):
        arguments = tool.arguments_model(kind="document", project_path=str(tmp_path / name))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(verification._ProjectCapability, "approval_preview", lambda *_: "")
            return tool.approval_preview(arguments, SimpleNamespace())
    assert "numeric formula results from visible cells on any sheet" in preview("a.xlsx")
    assert "formula results" not in preview("a.docx")


def test_user_sees_formula_errors_until_a_clean_version_is_checked():
    def seen(count=0, ambiguous=0, **output):
        return page(1, page_count=1, formula_check="errors_found" if count else "no_errors_found",
                    formula_errors={"count": count, "ambiguous": ambiguous}, **output)

    broken = review("Create forecast.xlsx", seen(4))
    assert broken.failures == ["forecast.xlsx: 4 formulas show errors after recalculation."] and not broken.reminders
    assert not review("Create forecast.xlsx", seen(4), seen(revision="b")).failures
    unsure = review("Create forecast.xlsx", seen(ambiguous=1))
    assert not unsure.failures and "1 formula shows #N/A or #NAME?" in unsure.notes[0]
    skipped = review("Create forecast.xlsx", page(1, page_count=1, formula_check="unavailable"))
    assert not skipped.failures and "could not be recalculated" in skipped.notes[0]


def test_oversized_workbook_is_not_called_damaged(tmp_path):
    path = tmp_path / "large.xlsx"
    with ZipFile(path, "w", ZIP_DEFLATED) as target:
        target.writestr("xl/worksheets/sheet1.xml", b" " * (MAX_XML_BYTES + 1))
    result = documents.inspect_document({"project_path": str(path), "pages": [1],
        "document_revision": documents.file_revision(path.stat())}, tmp_path)
    assert result["failure_kind"] == "document_size_limit" and result["verification_status"] == "unavailable"
    failed = page(1, passed=False, inspection_complete=False, failure_kind="document_size_limit")
    report = review("Create forecast.xlsx", failed)
    assert not report.failures and "too large for this check" in report.notes[0]


def test_failed_recalculation_keeps_the_preview(tmp_path, monkeypatch):
    path = shipments(tmp_path / "book.xlsx", 4, text=False)
    # Without a chart, only the formula check needs the recalculated copy.
    from openpyxl import load_workbook
    book = load_workbook(path)
    book["Summary"]._charts = []
    book.save(path)

    def export(data, suffix, directory, engine, target):
        if target == "xlsx":
            raise subprocess.CalledProcessError(1, "synthetic")
        return b"pdf"

    monkeypatch.setattr(documents, "_export", export)
    metadata = {}
    assert documents._convert(path.read_bytes(), ".xlsx", tmp_path, Path("synthetic"), metadata=metadata) == b"pdf"
    assert metadata == {"formula_check": "unavailable"}


def test_second_pass_reuses_setup_but_never_the_first_settings(tmp_path, monkeypatch):
    first = tmp_path / "calc/profile/user"
    for name in ("extensions/state", "basic/Module1.xba", "registrymodifications.xcu"):
        (first / name).parent.mkdir(parents=True, exist_ok=True)
        (first / name).write_text("changed by the first pass")

    def export(command, *, cwd, **kwargs):
        (cwd / "source.pdf").write_bytes(b"pdf")

    monkeypatch.setattr(documents.subprocess, "run", export)
    assert documents._export(b"input", ".xlsx", tmp_path, Path("synthetic"), "pdf") == b"pdf"
    user = tmp_path / "profile/user"
    assert (user / "extensions/state").is_file() and not (user / "basic").exists()
    settings = (user / "registrymodifications.xcu").read_text()
    assert "DisableMacrosExecution" in settings and "DisableActiveContent" in settings


def test_worker_does_not_reserve_memory_for_every_cpu_thread():
    code = ("import sys, ctypes as C; sys.path.insert(0, sys.argv[1]); import app.runtime.inspection_worker\n"
            "import numpy\n"
            "k = C.WinDLL('kernel32'); k.GetCurrentProcess.restype = C.c_void_p\n"
            "v = (C.c_size_t * 9)(72); k.K32GetProcessMemoryInfo.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32]\n"
            "assert k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), v, 72); print(v[7] >> 20)")
    done = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(verification._APPLICATION_ROOT)],
                          capture_output=True, text=True, check=True, timeout=60)
    assert int(done.stdout) < 200


@pytest.mark.parametrize("rows,text", [(5000, True), (15000, False)])
def test_live_large_workbook_finishes_and_reports_its_errors(tmp_path, rows, text):
    if not office.local_engine(verification._APPLICATION_ROOT):
        pytest.skip("Optional pinned LibreOffice image is not installed")
    path = shipments(tmp_path / "Logistics.xlsx", rows, text=text)
    tool = verification.ProjectInspectCapability(None)
    result = invoke(tool, tmp_path, dict(kind="document", project_path=str(path), timeout_seconds=60))
    assert result.success, result.error
    output = result.output
    assert output["passed"], output
    assert output["spreadsheet_charts"] == {"static_previews": 1, "unsupported": 0}
    assert output["formula_check"] == ("errors_found" if text else "no_errors_found")
    assert output["formula_errors"]["cells"] == (["Summary!B5 #DIV/0!"] if text else [])
    assert output.get("numbers_stored_as_text", 0) == (rows * 7 if text else 0)
    assert output["formula_results_verified"] is False
    values = output["formula_values"]
    assert values["formulas"] == rows + 5 and values["cells"]["Shipments!N1"] == .25
    # Independent of the workbook: road shipments are every fourth row.
    expected = 0 if text else sum(i % 997 + .25 for i in range(0, rows, 4))
    assert values["cells"]["Summary!B1"] == pytest.approx(expected)
    assert "formula_values lists recalculated numbers" in output["scope"]
