"""Read formula errors and numeric results from a recalculated workbook."""
import math
import re

_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
# A leading zero marks a code such as 007. Those are meant to be text.
_NUMBER = re.compile(r"-?(?:0|[1-9]\d{0,14})(?:\.\d+)?")
_ERROR = re.compile(r"#[A-Z0-9/]{1,20}[!?]?")
# #N/A can be deliberate. #NAME? can be an Excel function that Calc does not have.
_AMBIGUOUS = {"#N/A", "#NAME?"}
_MAX_CELLS = 12
_MAX_VALUES = 60
_TRUE = ("1", "true")


def _sheets(package):
    book = "xl/workbook.xml"
    relations = package.relations(book)
    for sheet in package.xml(book).iter(_S + "sheet"):
        target, kind = relations.get(sheet.get(_R + "id"), ("", ""))
        if kind.endswith("/worksheet"):
            yield sheet.get("name", ""), sheet.get("state", "visible"), package.xml(target)


def has_formulas(package):
    return any(next(root.iter(_S + "f"), None) is not None for *_, root in _sheets(package))


def formula_results(package):
    """Return the errors and the visible numeric results of recalculated formulas."""
    counts, cells, visible, total = {}, [], [], 0
    for name, state, root in _sheets(package):
        hidden = [(int(c.get("min")), int(c.get("max"))) for c in root.iter(_S + "col")
                  if c.get("hidden") in _TRUE or c.get("width") == "0"]
        columns, formulas = {}, 0
        for row in root.iter(_S + "row"):
            shown = state == "visible" and row.get("hidden") not in _TRUE and row.get("ht") != "0"
            for cell in row.iter(_S + "c"):
                if cell.find(_S + "f") is None:
                    continue
                formulas += 1
                address, value = cell.get("r", "")[:10], cell.findtext(_S + "v") or ""
                if cell.get("t") == "e":
                    value = value if _ERROR.fullmatch(value) else "error"
                    counts[value] = counts.get(value, 0) + 1
                    if len(cells) < _MAX_CELLS:
                        cells.append(f"{name[:31]}!{address} {value}")
                elif shown and (number := _number(cell.get("t", "n"), value)) is not None:
                    columns.setdefault(address.rstrip("0123456789"), []).append((address, number))
        total += formulas
        visible.append((formulas, name, [column for key, column in columns.items() if not _in(key, hidden)]))
    errors = {"count": sum(n for value, n in counts.items() if value not in _AMBIGUOUS),
              "ambiguous": sum(n for value, n in counts.items() if value in _AMBIGUOUS),
              "types": dict(sorted(counts.items())), "cells": cells}
    return errors, _sample(visible, total)


def _in(column, ranges):
    from openpyxl.utils.cell import column_index_from_string

    return bool(ranges) and any(low <= column_index_from_string(column) <= high for low, high in ranges)


def _number(kind, value):
    """Return numbers and booleans only. Text from the file stays out of the receipt."""
    if kind == "b":
        return value == "1"
    try:
        number = float(value) if kind == "n" else math.nan
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() and abs(number) < 1e15 else number


def _sample(sheets, total):
    """Totals sit on sheets with few formulas, or at either end of a filled column."""
    values = {}
    for _, name, columns in sorted(sheets, key=lambda sheet: sheet[0]):
        for column in columns:
            for address, number in column if len(column) <= 20 else column[:3] + column[-3:]:
                if len(values) < _MAX_VALUES:
                    values[f"{name[:31]}!{address}"] = number
    return {"formulas": total, "shown": len(values), "cells": values}


def numbers_stored_as_text(package):
    """SUM and AVERAGE skip these cells without an error."""
    shared = []
    for target, kind in package.relations("xl/workbook.xml").values():
        if kind.endswith("/sharedStrings"):
            shared = [bool(_NUMBER.fullmatch("".join(t.text or "" for t in item.iter(_S + "t"))))
                      for item in package.xml(target).iter(_S + "si")]
    total = 0
    for *_, root in _sheets(package):
        for cell in root.iter(_S + "c"):
            if cell.get("t") == "s":
                total += shared[int(cell.findtext(_S + "v"))]
            elif cell.get("t") == "inlineStr":
                total += bool(_NUMBER.fullmatch("".join(t.text or "" for t in cell.iter(_S + "t"))))
    return total
