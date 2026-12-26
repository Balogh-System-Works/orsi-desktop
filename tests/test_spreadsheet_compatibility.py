"""Faults that desktop Excel shows and the Calc preview hides. Expected results were observed in Excel."""
from io import BytesIO
from zipfile import ZipFile

import pytest

from app.capabilities import project_verification as verification
from app.conversation.attachment_processing import _OfficePackage
from app.runtime import document_inspection as documents, office_preview as office
from app.runtime.cancellation import CancellationToken
from app.runtime.spreadsheet_compatibility import excel_problems
from tests.support.receipts import page, review
from tests.test_artifact_verification import invoke


def book_with_table(ref="A1:B4", name="Costs", headers=("Region", "Cost")):
    from openpyxl import Workbook
    from openpyxl.worksheet.table import Table

    book = Workbook()
    sheet = book.active
    sheet.append([*headers, None, "Month", "Total"])
    for i in range(3):
        sheet.append([f"R{i}", i, None, i, i])
    sheet.add_table(Table(displayName=name, ref=ref))
    return book


def book_with_chart(finish=True, area=None, anchor="D2"):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference

    book = Workbook()
    sheet = book.active
    for row in (["Region", "Cost"], ["West", 3], ["East", 4]):
        sheet.append(row)
    chart = BarChart()
    chart.title, chart.x_axis.title = "Private title", "Region"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=3))
    if finish:
        chart.title.overlay = chart.x_axis.title.overlay = False
        chart.x_axis.delete = chart.y_axis.delete = False
    sheet.add_chart(chart, anchor)
    if area:
        sheet.print_area = area
    return book


def problems(book, change=lambda name, data: data):
    source, stream = BytesIO(), BytesIO()
    book.save(source)
    with ZipFile(source) as package, ZipFile(stream, "w") as target:
        for name in package.namelist():
            target.writestr(name, change(name, package.read(name)))
    found = excel_problems(_OfficePackage(stream, CancellationToken()))
    items = found.pop("items")
    assert sum(found.values()) == len(items)
    return {kind: count for kind, count in found.items() if count}, items


def in_table(before, after):
    def change(name, data):
        if not name.startswith("xl/tables/"):
            return data
        assert before in data
        return data.replace(before, after)
    return change


def test_healthy_tables_are_not_reported():
    book = book_with_table(headers=("Region", "Cost\nUSD"))  # Excel stores this header with a line break.
    book.active.auto_filter.ref = "D1:E4"  # A filter elsewhere on the sheet is allowed.
    assert problems(book) == ({}, [])
    assert problems(book_with_table(name="ABCD12")) == ({}, [])  # Past the last column XFD


@pytest.mark.parametrize("area", ["A1:B4", "A1:A4"])
def test_second_filter_on_a_table_is_reported(area):
    book = book_with_table()
    book.active.title, book.active.auto_filter.ref = "Shipments", area
    kinds, items = problems(book)
    assert kinds == {"repair": 1}
    assert items == ["Shipments: Excel has to repair the table at A1:B4 because the sheet has a second filter on the same cells"]


@pytest.mark.parametrize("reason,build,change", [
    ("merged cells", lambda: merged(), None),
    ("looks like a cell address", lambda: book_with_table(name="Q1"), None),
    ("two headers are the same", book_with_table, in_table(b'name="Cost"', b'name="region"')),
    ("a header cell is empty", book_with_table, in_table(b'name="Cost"', b'name="Other"')),
    ("a header cell is empty", lambda: book_with_table(headers=("Region", 2024)), None),
    ("a header cell is empty", lambda: book_with_table(headers=("Region", None)), None),
])
@pytest.mark.filterwarnings("ignore:File may not be readable")
def test_tables_that_excel_repairs_are_reported(reason, build, change):
    kinds, items = problems(build(), change or (lambda name, data: data))
    assert kinds == {"repair": 1} and reason in items[0]


def merged():
    book = book_with_table()
    book.active.merge_cells("A3:B3")
    return book


def test_overlapping_and_repeated_tables_are_reported():
    from openpyxl.worksheet.table import Table

    book = book_with_table()
    other = book.create_sheet()
    for row in (["a", "b"], [1, 2]):
        other.append(row)
    other.add_table(Table(displayName="Second", ref="A1:B2"))
    assert problems(book) == ({}, [])
    _, items = problems(book, lambda name, data: data.replace(b"Second", b"COSTS"))
    assert len(items) == 1 and "another table has the same name" in items[0]
    book.active.add_table(Table(displayName="Third", ref="B1:B4"))
    assert "it overlaps another table" in problems(book)[1][0]


def test_library_defaults_hide_axes_and_overlap_titles():
    kinds, items = problems(book_with_chart(finish=False))
    assert kinds == {"axis_labels": 1, "title_overlap": 1}
    assert items[0] == "Sheet: chart 1 has no axis labels in Excel" and "Private title" not in str(items)
    assert problems(book_with_chart()) == ({}, [])


def test_axis_hidden_on_purpose_is_not_a_fault():
    book = book_with_chart()
    book.active._charts[0].y_axis.delete = True
    assert problems(book) == ({}, [])


@pytest.mark.parametrize("part,before,after", [
    ("xl/workbook.xml", b"<workbookPr", b'<fileVersion appName="xl" lastEdited="4"/><workbookPr'),
    ("docProps/app.xml", None, b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                               b"<Application>Microsoft Excel</Application><AppVersion>12.0000</AppVersion></Properties>"),
])
def test_excel_2007_style_files_keep_their_axes(part, before, after):
    # XlsxWriter writes both markers and leaves the same settings out.
    def change(name, data):
        if name != part:
            return data
        return after if before is None else data.replace(before, after, 1)
    assert problems(book_with_chart(finish=False), change) == ({}, [])


@pytest.mark.parametrize("area,cut", [("A1:K20", 1), ("A1:L16", 0), ("A1:L10", 1), ("A1:B3", 0), (None, 0)])
def test_chart_must_fit_the_print_area(area, cut):
    # The default 15 x 7.5 cm chart at D2 reaches into column L and row 16.
    kinds, items = problems(book_with_chart(area=area))
    assert kinds == ({"print_cut": 1} if cut else {}) and len(items) == cut


def test_column_widths_move_the_chart_edge():
    book = book_with_chart(area="A1:H20")
    assert problems(book)[0] == {"print_cut": 1}
    for column in "DEFGH":
        book.active.column_dimensions[column].width = 20
    assert problems(book) == ({}, [])
    book.active.column_dimensions["G"].hidden = book.active.column_dimensions["H"].hidden = True
    assert problems(book)[0] == {"print_cut": 1}


def test_hidden_sheets_stay_unnamed():
    book = book_with_table()
    book.active.auto_filter.ref = "A1:B4"
    book.active.title, book.active.sheet_state = "Salaries", "hidden"
    book.create_sheet("Shown")
    book.active = 1
    kinds, items = problems(book)
    assert kinds == {"repair": 1} and items[0].startswith("Hidden sheet: ") and "Salaries" not in items[0]


def test_result_survives_without_a_renderer_and_a_failed_check_is_stated(tmp_path, monkeypatch):
    path = tmp_path / "book.xlsx"
    book_with_chart(finish=False).save(path)
    spec = {"project_path": str(path), "pages": [1], "document_revision": documents.file_revision(path.stat())}
    result = documents.inspect_document(spec, tmp_path)
    assert result["failure_kind"] == "office_renderer_unavailable" and result["excel_problems"]["axis_labels"] == 1
    monkeypatch.setattr("app.runtime.spreadsheet_compatibility.excel_problems", lambda package: 1 / 0)
    result = documents.inspect_document(spec, tmp_path)
    assert result["excel_check"] == "unavailable" and "excel_problems" not in result


def test_user_sees_excel_faults_until_a_clean_version_is_checked():
    broken = page(1, page_count=1, excel_problems={"repair": 2, "axis_labels": 1, "title_overlap": 0, "print_cut": 2,
                                                   "items": ["Private sheet: detail"]})
    report = review("Create forecast.xlsx", broken)
    assert report.failures == ["forecast.xlsx: Excel will report a problem with this file and repair it when it opens.",
                               "forecast.xlsx: 1 chart has no axis labels in Excel.",
                               "forecast.xlsx: 2 charts are cut off when printed."]
    assert not report.reminders and "Private" not in str(report.failures)
    assert not review("Create forecast.xlsx", broken, page(1, page_count=1, revision="b")).failures
    skipped = review("Create forecast.xlsx", page(1, page_count=1, excel_check="unavailable"))
    assert not skipped.failures and "could not be checked for problems that only Excel shows" in skipped.notes[0]


def test_live_inspection_reports_what_the_preview_hides(tmp_path):
    if not office.local_engine(verification._APPLICATION_ROOT):
        pytest.skip("Optional pinned LibreOffice image is not installed")
    path = tmp_path / "book.xlsx"
    book = book_with_chart(finish=False, area="A1:K20")
    book.save(path)
    result = invoke(verification.ProjectInspectCapability(None), tmp_path,
                    dict(kind="document", project_path=str(path), timeout_seconds=60))
    assert result.success and result.output["passed"], result.error or result.output
    assert result.output["excel_check"] == "problems_found" and len(result.output["excel_problems"]["items"]) == 3
    assert "Correct or report them" in result.output["scope"]


def test_each_finished_check_is_reported_before_the_slow_preview(tmp_path, monkeypatch):
    path = tmp_path / "book.xlsx"
    book_with_chart(finish=False).save(path)
    stages = []
    monkeypatch.setattr(documents, "verify_image", lambda *args, **kwargs: None)
    monkeypatch.setattr(documents, "local_engine", lambda root: tmp_path / "soffice.com")

    def export(*args):
        assert [stage["excel_check"] for stage in stages] == ["problems_found"] * len(stages) and stages
        raise RuntimeError("synthetic")

    monkeypatch.setattr(documents, "_export", export)
    result = documents.inspect_document({"project_path": str(path), "pages": [1],
        "document_revision": documents.file_revision(path.stat()), "office_engine": str(tmp_path / "soffice.com")},
        tmp_path, lambda metadata: stages.append(dict(metadata)))
    assert result["failure_kind"] == "office_conversion_failed"
    assert "formula_check" not in stages[0] and stages[1]["formula_check"] == "no_formulas"


@pytest.mark.parametrize("finished", [True, False])
def test_stopped_preview_keeps_only_finished_checks(tmp_path, monkeypatch, finished):
    import json

    path = tmp_path / "book.xlsx"
    book_with_chart(finish=False).save(path)
    found = {"repair": 0, "axis_labels": 1, "title_overlap": 0, "print_cut": 0, "items": ["Sheet: chart 1"]}
    lines = json.dumps({"finished": {"excel_check": "problems_found", "excel_problems": found, "other": "private"}}) + "\n"
    output = (lines if finished else "") + '{"inspection_pixels": {"screenshot.png": "private'
    monkeypatch.setattr(verification, "run_worker", lambda *args, **kwargs: {"exit_code": None,
        "stop_reason": "timeout", "output": output, "output_truncated": False, "owned_processes_released": True})
    result = invoke(verification.ProjectInspectCapability(None), tmp_path,
                    dict(kind="document", project_path=str(path), timeout_seconds=60)).output
    assert result["passed"] is False and result["failure_kind"] == "timeout" and "private" not in str(result)
    assert result.get("excel_problems") == (found if finished else None)
    assert ("Correct or report" in result["error"]) == ("document_stamp" in result) == finished


def test_user_sees_faults_found_before_a_timeout():
    stopped = page(1, passed=False, inspection_complete=False, failure_kind="timeout", stop_reason="timeout",
                   excel_problems={"repair": 1, "items": []})
    report = review("Check forecast.xlsx", stopped)
    assert report.failures == ["forecast.xlsx: Excel will report a problem with this file and repair it when it opens."]
    assert "the check timed out" in report.notes[0]
