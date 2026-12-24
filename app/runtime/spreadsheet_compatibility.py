"""Find faults that only desktop Excel shows. Calc opens and previews these files normally.

Every rule was confirmed by opening small test files in Excel. A fault is
reported only when the file leaves out a setting or breaks a table rule. An
axis that the author hid on purpose is not a fault.
"""
import re

_BASE = "http://schemas.openxmlformats.org/"
_S = "{" + _BASE + "spreadsheetml/2006/main}"
_C = "{" + _BASE + "drawingml/2006/chart}"
_D = "{" + _BASE + "drawingml/2006/spreadsheetDrawing}"
_R = "{" + _BASE + "officeDocument/2006/relationships}"
_AREA = re.compile(r"\$?([A-Za-z]{1,3})\$?([1-9]\d{0,6})(?::\$?([A-Za-z]{1,3})\$?([1-9]\d{0,6}))?")
_CELL_NAME = re.compile(r"([A-Za-z]{1,3})([1-9]\d{0,6})")
_TRUE = ("1", "true")
_MAX_ITEMS = 12
_EMU = 9525  # Per pixel at 96 DPI
_SLACK = 8  # Pixels. Column widths depend on the font.

_TEXT = {"axis_labels": "chart {} has no axis labels in Excel",
         "title_overlap": "chart {} has a title that Excel shows on top of the plot or labels",
         "print_cut": "chart {} is cut off by the print area"}


def excel_problems(package):
    """Return counts and short descriptions. Table names, headers and titles stay in the file."""
    found = {"repair": 0, "axis_labels": 0, "title_overlap": 0, "print_cut": 0, "items": []}

    def add(kind, sheet, text):
        found[kind] += 1
        if len(found["items"]) < _MAX_ITEMS:
            found["items"].append(f"{sheet}: {text}")

    book = "xl/workbook.xml"
    root, relations = package.xml(book), package.relations(book)
    defaults_visible = _excel_2007(package, root)
    areas = {n.get("localSheetId"): n.text or "" for n in root.iter(_S + "definedName")
             if n.get("name") == "_xlnm.Print_Area"}
    names = set()
    for index, sheet in enumerate(root.iter(_S + "sheet")):
        part, kind = relations.get(sheet.get(_R + "id"), ("", ""))
        if not kind.endswith("/worksheet"):
            continue
        links = package.relations(part)
        tables = [package.xml(target) for target, kind in links.values() if kind.endswith("/table")]
        drawings = [target for target, kind in links.values() if kind.endswith("/drawing")]
        visible = sheet.get("state", "visible") == "visible"
        if not tables and not (visible and drawings):
            continue  # Do not parse a large data sheet without need.
        content = package.xml(part)
        label = sheet.get("name", "")[:31] if visible else "Hidden sheet"
        for text in _tables(package, relations, content, tables, names):
            add("repair", label, text)
        if visible:
            number = 0
            for drawing in drawings:
                for anchor, chart in _charts(package, drawing):
                    number += 1
                    faults = [] if defaults_visible else _settings(chart)
                    if _cut(anchor, content, areas.get(str(index), "")):
                        faults.append("print_cut")
                    for fault in faults:
                        add(fault, label, _TEXT[fault].format(number))
    return found


def _excel_2007(package, book):
    """Excel 2007 left these chart settings out, so Excel reads its files with visible axes."""
    version = book.find(_S + "fileVersion")
    if version is not None and version.get("appName") == "xl" and version.get("lastEdited") == "4":
        return True
    if "docProps/app.xml" not in package.names:
        return False
    values = {node.tag.rsplit("}", 1)[-1]: node.text or "" for node in package.xml("docProps/app.xml")}
    return values.get("Application") == "Microsoft Excel" and values.get("AppVersion", "").startswith("12.")


# --- Tables: Excel removes a table that breaks one of these rules ------------

def _tables(package, relations, sheet, tables, names):
    filters = [_box(node.get("ref", "")) for node in sheet.findall(_S + "autoFilter")]
    merged = [_box(node.get("ref", "")) for node in sheet.iter(_S + "mergeCell")]
    seen = []
    for table in tables:
        ref, name = table.get("ref", ""), table.get("displayName", "")
        area = _box(ref)
        if area is None:
            continue
        where = f"Excel has to repair the table at {ref} "
        if any(_overlap(area, other) for other in filters):
            yield where + "because the sheet has a second filter on the same cells"
        if any(_overlap(area, other) for other in merged):
            yield where + "because it contains merged cells"
        if any(_overlap(area, other) for other in seen):
            yield where + "because it overlaps another table"
        seen.append(area)
        cell = _CELL_NAME.fullmatch(name)
        if cell and _column(cell[1]) <= 16384 and int(cell[2]) <= 1048576:
            yield where + "because its name looks like a cell address"
        elif name.casefold() in names:
            yield where + "because another table has the same name"
        names.add(name.casefold())
        if table.get("headerRowCount", "1") != "0":
            titles = [_plain(node.get("name", "")) for node in table.iter(_S + "tableColumn")]
            if len(set(titles)) < len(titles):
                yield where + "because two headers are the same"
            elif _headers(package, relations, sheet, area) not in (None, titles):
                yield where + "because a header cell is empty, a number or different from its column name"


def _plain(text):
    text = re.sub(r"_x([0-9A-Fa-f]{4})_", lambda match: chr(int(match[1], 16)), text)
    return " ".join(text.split()).casefold()


def _headers(package, relations, sheet, area):
    """Read the header cells as text. Return None if one cannot be compared."""
    left, top, right, _ = area
    row = next((r for r in sheet.iter(_S + "row") if r.get("r") == str(top)), None)
    if row is None:
        return None
    shared, result = None, {}
    for cell in row.iter(_S + "c"):
        match = _AREA.fullmatch(cell.get("r", ""))
        if not match or not left <= _column(match[1]) <= right:
            continue
        kind, node = cell.get("t", "n"), cell
        if cell.find(_S + "f") is not None:
            return None
        if kind == "s":
            if shared is None:
                part = next(t for t, k in relations.values() if k.endswith("/sharedStrings"))
                shared = package.xml(part).findall(_S + "si")
            node = shared[int(cell.findtext(_S + "v"))]
        elif kind != "inlineStr":
            return []  # A number or date is never a valid header.
        if next(node.iter(_S + "rPh"), None) is not None:
            return None  # Pronunciation text is not part of the header.
        result[_column(match[1])] = _plain("".join(t.text or "" for t in node.iter(_S + "t")))
    return [result.get(column, "") for column in range(left, right + 1)]


# --- Charts ------------------------------------------------------------------

def _charts(package, drawing):
    links = package.relations(drawing)
    for anchor in package.xml(drawing):
        for node in anchor.iter(_C + "chart"):
            target, kind = links.get(node.get(_R + "id"), ("", ""))
            if kind.endswith("/chart"):
                yield anchor, package.xml(target)


def _settings(chart):
    faults = []
    plot = chart.find(f"{_C}chart/{_C}plotArea")
    axes = [] if plot is None else [n for n in plot if n.tag.removeprefix(_C) in ("catAx", "valAx", "dateAx", "serAx")]
    if any(axis.find(_C + "delete") is None for axis in axes):
        faults.append("axis_labels")
    titles = [chart.find(f"{_C}chart/{_C}title"), *(axis.find(_C + "title") for axis in axes)]
    if any(title is not None and title.find(_C + "overlay") is None
           and title.find(f"{_C}layout/{_C}manualLayout") is None for title in titles):
        faults.append("title_overlap")
    return faults


def _cut(anchor, sheet, print_area):
    """Report a chart that prints partly. One entirely outside can be deliberate."""
    areas = [_box(part.rsplit("!", 1)[-1]) for part in print_area.split(",")] if print_area else []
    if not areas or None in areas:
        return False
    across, down = _positions(sheet)
    start = anchor.find(_D + "from")
    if start is None:
        return False

    def point(node):
        return (across(int(node.findtext(_D + "col"))) + int(node.findtext(_D + "colOff") or 0) / _EMU,
                down(int(node.findtext(_D + "row"))) + int(node.findtext(_D + "rowOff") or 0) / _EMU)

    x1, y1 = point(start)
    end, size = anchor.find(_D + "to"), anchor.find(_D + "ext")
    if end is not None:
        x2, y2 = point(end)
    elif size is not None:
        x2, y2 = x1 + int(size.get("cx")) / _EMU, y1 + int(size.get("cy")) / _EMU
    else:
        return False
    partly = False
    for left, top, right, bottom in areas:
        a, b, c, d = across(left - 1), down(top - 1), across(right), down(bottom)
        if a - _SLACK <= x1 and b - _SLACK <= y1 and x2 <= c + _SLACK and y2 <= d + _SLACK:
            return False
        partly = partly or x1 < c - _SLACK and a + _SLACK < x2 and y1 < d - _SLACK and b + _SLACK < y2
    return partly


def _positions(sheet):
    """Return functions from a zero-based column or row to its pixel offset."""
    layout = sheet.find(_S + "sheetFormatPr")
    layout = {} if layout is None else layout.attrib
    width = lambda value: int(float(value) * 7 + 5)
    wide = width(layout["defaultColWidth"]) if layout.get("defaultColWidth") else 64
    high = float(layout.get("defaultRowHeight") or 15) * 96 / 72
    columns = [(int(c.get("min")), int(c.get("max")), 0 if c.get("hidden") in _TRUE else width(c.get("width")))
               for c in sheet.iter(_S + "col") if c.get("width") or c.get("hidden") in _TRUE]
    rows = [(int(r.get("r")), 0 if r.get("hidden") in _TRUE else float(r.get("ht")) * 96 / 72)
            for r in sheet.iter(_S + "row") if r.get("r") and (r.get("ht") or r.get("hidden") in _TRUE)]
    return (lambda n: n * wide + sum((min(high_, n) - low + 1) * (size - wide) for low, high_, size in columns if low <= n),
            lambda n: n * high + sum(size - high for row, size in rows if row <= n))


# --- Cell ranges ---------------------------------------------------------------

def _column(letters):
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - 64
    return number


def _box(ref):
    match = _AREA.fullmatch(ref.strip())
    if not match:
        return None
    left, top = _column(match[1]), int(match[2])
    return left, top, _column(match[3]) if match[3] else left, int(match[4]) if match[4] else top


def _overlap(a, b):
    return b is not None and a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]
