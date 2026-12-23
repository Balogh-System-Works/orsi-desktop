"""Passive chart previews with untrusted worksheet text and stale caches."""
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from app.conversation.attachment_processing import _OfficePackage
from app.runtime import document_inspection as documents, office_preview as office
from app.runtime.cancellation import CancellationToken
from app.runtime.spreadsheet_charts import print_copy
from tests.test_office_workflow import forecast


def workbook(**kwargs):
    stream = BytesIO()
    forecast(stream, "TEST", 100, **kwargs)
    return stream.getvalue()


def edit(data, name, old, new):
    stream = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(stream, "w") as out:
        for part in original.namelist():
            content = original.read(part)
            if part == name:
                assert old in content
                content = content.replace(old, new)
            out.writestr(part, content)
    return stream.getvalue()


def convert(data):
    package = _OfficePackage(BytesIO(data), CancellationToken())
    with package.zip:
        office.check_package(package, ".xlsx")
        return print_copy(package, lambda: pytest.fail("unexpected recalculation"))


def graphics(data):
    with ZipFile(BytesIO(data)) as book:
        return [ET.fromstring(book.read(n)) for n in book.namelist() if n.endswith(".svg")]


def test_passive_print_copy_preserves_anchor_and_ignores_stale_points():
    original = edit(workbook(), "xl/charts/chart1.xml", b"<c:v>100</c:v>", b"<c:v>-999</c:v>")
    printed, stats = convert(original)
    assert stats == {"static_previews": 1, "unsupported": 0}
    svg, = graphics(printed)
    assert "-999" not in list(svg.itertext())
    assert {"East", "West", "Week 1", "Week 4", "100"} <= set(svg.itertext())
    with ZipFile(BytesIO(printed)) as book, ZipFile(BytesIO(original)) as source:
        for name in ("xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml", "xl/charts/chart1.xml"):
            assert source.read(name) == book.read(name)
        drawing = "xl/drawings/drawing1.xml"
        before = ET.fromstring(source.read(drawing))[0]
        after = ET.fromstring(book.read(drawing))[0]
        assert [ET.tostring(n) for n in before[:2]] == [ET.tostring(n) for n in after[:2]]
        assert after[2].tag.endswith("}pic")
        assert b"graphicFrame" not in book.read(drawing)


@pytest.mark.parametrize("kind,primitive", [
    ("column", "rect"), ("bar", "rect"), ("line", "polyline"), ("pie", "path"), ("doughnut", "path"),
    ("scatter", "circle"), ("area", "polygon")])
def test_local_chart_text_cannot_supply_markup_or_links(kind, primitive):
    import xlsxwriter

    stream = BytesIO()
    with xlsxwriter.Workbook(stream, {"in_memory": True}) as book:
        sheet = book.add_worksheet("O'Brien")
        sheet.write_row("A1", [1 if kind == "scatter" else "Alpha", 2])
        sheet.write_row("A2", [4 if kind == "scatter" else "Beta", 7])
        chart = book.add_chart({"type": kind})
        chart.add_series({"categories": "='O''Brien'!$A$1:$A$2", "values": "='O''Brien'!$B$1:$B$2"})
        chart.set_title({"name": '</text><image href="file:///test"/><text>'})
        sheet.insert_chart("C4", chart)
    data, stats = convert(stream.getvalue())
    assert stats["static_previews"] == 1
    svg, = graphics(data)
    assert primitive in {n.tag.split("}")[-1] for n in svg}
    assert any("<image" in t for t in svg.itertext())
    for n in svg.iter():
        assert n.tag.split("}")[-1] in {"svg", "rect", "path", "line", "polyline", "polygon", "circle", "text"}
        assert not any(k.endswith("href") or "file:" in v for k, v in n.items())


@pytest.mark.parametrize("name,old,new", [
    ("xl/charts/chart1.xml", b"Dispatch!$B$4:$B$7", b"Dispatch!$B$4:$B$1048576"),
    ("xl/charts/chart1.xml", b"Dispatch!$B$4:$B$7", b"Dispatch!$B$4:$C$7"),
    ("xl/charts/chart1.xml", b"Dispatch!$B$4:$B$7", b"Other!$B$4:$B$7"),
    ("xl/charts/chart1.xml", b'val="clustered"', b'val="percentStacked"'),
    ("xl/worksheets/sheet1.xml", b"<v>100</v>", b"<v>NaN</v>"),
    ("xl/worksheets/sheet1.xml", b'<row r="4"', b'<row hidden="1" r="4"'),
    ("xl/workbook.xml", b'<sheet name="Dispatch"', b'<sheet state="hidden" name="Dispatch"'),
])
def test_unsupported_chart_never_guesses_from_cached_values(name, old, new):
    data, stats = convert(edit(workbook(), name, old, new))
    assert data is None and stats == {"static_previews": 0, "unsupported": 1}


@pytest.mark.parametrize("name,old,new", [
    ("xl/charts/chart1.xml", b"Dispatch!$B$3", b"[external.xlsx]Sheet!$B$3"),
    ("xl/charts/chart1.xml", b"Dispatch!$B$3", b'WEBSERVICE("https://example.invalid")'),
    ("xl/drawings/_rels/drawing1.xml.rels", b'Target="../charts/chart1.xml"',
     b'TargetMode="External" Target="https://example.invalid/blocked"'),
    ("xl/worksheets/sheet1.xml", b"</worksheet>", b"<oleObject/></worksheet>"),
])
def test_blocked_chart_workbooks_cannot_trigger_either_export(tmp_path, monkeypatch, name, old, new):
    data = edit(workbook(formula_series=True), name, old, new)
    monkeypatch.setattr(documents, "_export", lambda *args: pytest.fail("unexpected converter launch"))
    with pytest.raises(office.UnsupportedContent):
        documents._convert(data, ".xlsx", tmp_path, Path("synthetic"))
    assert not list(tmp_path.iterdir())


def test_stacked_columns_share_category_positions():
    original = edit(workbook(), "xl/charts/chart1.xml", b'val="clustered"', b'val="stacked"')
    svg, = graphics(convert(original)[0])
    bars = [n for n in svg if n.tag.endswith("}rect") and float(n.get("height")) > 12
            and n.get("fill") != "#FFFFFF"]
    assert len(bars) == 8
    for first, second in zip(bars[::2], bars[1::2]):
        assert first.get("x") == second.get("x")
        assert float(first.get("y")) == pytest.approx(float(second.get("y")) + float(second.get("height")), abs=.01)


def test_formula_chart_uses_separate_protected_profiles(tmp_path, monkeypatch):
    from app.runtime import spreadsheet_charts as charts

    exports = []

    def export(command, *, cwd, env, **kwargs):
        settings = (cwd / "profile/user/registrymodifications.xcu").read_text()
        assert 'DisableActiveContent" oor:op="fuse"><value>true' in settings
        assert 'DisableMacrosExecution" oor:op="fuse"><value>true' in settings
        assert 'BlockUntrustedRefererLinks" oor:op="fuse"><value>true' in settings
        assert 'OOXMLRecalcMode" oor:op="fuse"><value>0' in settings
        assert env["SAL_DISABLE_OPENCL"] == "1"
        assert "--headless" in command
        exports.append(cwd)
        if command[command.index("--convert-to") + 1] == "xlsx":
            (cwd / "source.xlsx").write_bytes(workbook())
        else:
            assert len(graphics(Path(command[-1]).read_bytes())) == 1
            (cwd / "source.pdf").write_bytes(b"synthetic")

    monkeypatch.setattr(documents.subprocess, "run", export)
    data = workbook(formula_series=True)
    assert documents._convert(data, ".xlsx", tmp_path, Path("synthetic")) == b"synthetic"
    assert exports == [tmp_path / "calc", tmp_path]

    # Revalidate the generated copy even if the transformation returns unsafe content.
    unsafe = edit(data, "xl/charts/chart1.xml", b"Dispatch!$B$3", b"[external.xlsx]Sheet!$B$3")
    monkeypatch.setattr(charts, "print_copy", lambda *args: (unsafe, {}))
    with pytest.raises(office.UnsupportedContent):
        documents._convert(data, ".xlsx", tmp_path, Path("synthetic"))
    assert len(exports) == 2
