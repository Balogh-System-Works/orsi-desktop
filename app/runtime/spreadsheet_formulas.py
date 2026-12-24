"""Read formula errors from a recalculated workbook. Counts and cell addresses only."""
import re

_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
# A leading zero marks a code such as 007. Those are meant to be text.
_NUMBER = re.compile(r"-?(?:0|[1-9]\d{0,14})(?:\.\d+)?")
_ERROR = re.compile(r"#[A-Z0-9/]{1,20}[!?]?")
# #N/A can be deliberate. #NAME? can be an Excel function that Calc does not have.
_AMBIGUOUS = {"#N/A", "#NAME?"}
_MAX_CELLS = 12


def _sheets(package):
    book = "xl/workbook.xml"
    relations = package.relations(book)
    for sheet in package.xml(book).iter(_S + "sheet"):
        target, kind = relations.get(sheet.get(_R + "id"), ("", ""))
        if kind.endswith("/worksheet"):
            yield sheet.get("name", ""), package.xml(target)


def has_formulas(package):
    return any(next(root.iter(_S + "f"), None) is not None for _, root in _sheets(package))


def formula_errors(package):
    """Return the cells whose formula currently shows an error."""
    counts, cells = {}, []
    for name, root in _sheets(package):
        for cell in root.iter(_S + "c"):
            if cell.get("t") != "e" or cell.find(_S + "f") is None:
                continue
            value = cell.findtext(_S + "v") or ""
            value = value if _ERROR.fullmatch(value) else "error"
            counts[value] = counts.get(value, 0) + 1
            if len(cells) < _MAX_CELLS:
                cells.append(f"{name[:31]}!{cell.get('r', '')[:10]} {value}")
    return {"count": sum(n for value, n in counts.items() if value not in _AMBIGUOUS),
            "ambiguous": sum(n for value, n in counts.items() if value in _AMBIGUOUS),
            "types": dict(sorted(counts.items())), "cells": cells}


def numbers_stored_as_text(package):
    """SUM and AVERAGE skip these cells without an error."""
    shared = []
    for target, kind in package.relations("xl/workbook.xml").values():
        if kind.endswith("/sharedStrings"):
            shared = [bool(_NUMBER.fullmatch("".join(t.text or "" for t in item.iter(_S + "t"))))
                      for item in package.xml(target).iter(_S + "si")]
    total = 0
    for _, root in _sheets(package):
        for cell in root.iter(_S + "c"):
            if cell.get("t") == "s":
                total += shared[int(cell.findtext(_S + "v"))]
            elif cell.get("t") == "inlineStr":
                total += bool(_NUMBER.fullmatch("".join(t.text or "" for t in cell.iter(_S + "t"))))
    return total
