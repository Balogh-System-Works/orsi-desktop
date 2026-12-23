"""Passive previews for native DrawingML charts while Calc blocks active objects.

Read only bounded local worksheet references. Do not copy chart XML, hyperlinks,
formulas or cached series into the graphic. Only the private print copy changes.
"""
from io import BytesIO
import math
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from app.runtime.office_preview import UnsupportedContent

_BASE = "http://schemas.openxmlformats.org/"
_R = _BASE + "officeDocument/2006/relationships"
_NS = {
    "s": _BASE + "spreadsheetml/2006/main",
    "c": _BASE + "drawingml/2006/chart",
    "d": _BASE + "drawingml/2006/spreadsheetDrawing",
    "a": _BASE + "drawingml/2006/main",
}
_ID = "{" + _R + "}id"
_MAX_CHARTS = 16
_MAX_POINTS = 512
_COLORS = ("#4F81BD", "#C0504D", "#9BBB59", "#8064A2", "#4BACC6", "#F79646",
           "#264478", "#A63603", "#117864", "#92547D", "#246B8E", "#AE780C")


class UnsupportedChart(ValueError):
    """Leave this object under the normal active-content block."""


def _text(node):
    return "".join(part.text or "" for part in node.findall(".//s:t", _NS))


class _Cells:
    """Read sheet data without opening arbitrary paths or expanding sparse ranges."""

    def __init__(self, package, refresh=None):
        self.package = package
        self.refresh = refresh
        self.recalculated = None
        self.sheets = {}
        self.shared = []
        book = "xl/workbook.xml"
        relations = package.relations(book)
        for sheet in package.xml(book).findall("s:sheets/s:sheet", _NS):
            target, kind = relations.get(sheet.get(_ID), ("", ""))
            if kind == _R + "/worksheet" and sheet.get("state", "visible") == "visible":
                self.sheets[sheet.get("name", "").casefold()] = target
        for target, kind in relations.values():
            if kind == _R + "/sharedStrings":
                self.shared = [_text(n) for n in package.xml(target).findall("s:si", _NS)]
                break
        self.loaded = {}

    def _sheet(self, name):
        if name not in self.loaded:
            root = self.package.typed_xml(self.sheets[name], "{" + _NS["s"] + "}worksheet")
            hidden = [(int(c.get("min")), int(c.get("max"))) for c in root.findall("s:cols/s:col", _NS)
                      if c.get("hidden") in ("1", "true") or c.get("width") == "0"]
            cells = {}
            for row in root.findall("s:sheetData/s:row", _NS):
                if row.get("hidden") in ("1", "true") or row.get("ht") == "0":
                    continue
                for cell in row.findall("s:c", _NS):
                    cells[cell.get("r")] = cell
            self.loaded[name] = cells, hidden
        return self.loaded[name]

    def read(self, ref):
        from openpyxl.utils.cell import get_column_letter, range_boundaries

        if len(ref) > 128:
            raise UnsupportedChart
        match = re.fullmatch(r"(?:'((?:[^']|'')+)'|([^'!]+))!(\$?[A-Za-z]{1,3}\$?\d{1,7}"
                             r"(?::\$?[A-Za-z]{1,3}\$?\d{1,7})?)", ref)
        if not match:
            raise UnsupportedChart
        quoted, bare, address = match.groups()
        name = (quoted or bare).replace("''", "'").casefold()
        x, y, end_x, end_y = range_boundaries(address.upper())
        if not (1 <= x <= end_x <= 16384 and 1 <= y <= end_y <= 1048576
                and (x == end_x or y == end_y) and max(end_x - x, end_y - y) < _MAX_POINTS):
            raise UnsupportedChart
        cells, hidden = self._sheet(name)
        if any(lo <= end_x and hi >= x for lo, hi in hidden):
            raise UnsupportedChart
        values = []
        for i in range(max(end_x - x, end_y - y) + 1):
            cell = cells[get_column_letter(min(x + i, end_x)) + str(min(y + i, end_y))]
            if self.refresh and cell.find("s:f", _NS) is not None:
                if self.recalculated is None:
                    self.recalculated = _Cells(self.refresh())
                return self.recalculated.read(ref)
            kind = cell.get("t", "n")
            value = cell.findtext("s:v", namespaces=_NS)
            if kind == "inlineStr":
                value = _text(cell)
            elif kind == "s" and value and value.isdecimal():
                value = self.shared[int(value)]
            elif kind not in ("str", "n"):
                raise UnsupportedChart
            if not value or len(value) > 256:
                raise UnsupportedChart
            values.append(value)
        return values


def _values(node, cells):
    formula = node.findtext(".//c:f", namespaces=_NS)
    if formula:
        return cells.read(formula)
    direct = node.findtext("c:v", namespaces=_NS)
    if direct is not None:
        return [direct]
    points = node.findall("c:numLit/c:pt", _NS) or node.findall("c:strLit/c:pt", _NS)
    if not 0 < len(points) <= _MAX_POINTS or any(p.get("idx") != str(i) for i, p in enumerate(points)):
        raise UnsupportedChart
    return [p.findtext("c:v", namespaces=_NS) for p in points]


def _title(node, cells):
    if node is None:
        return ""
    text = node.find("c:tx", _NS)
    if text is None:
        return ""
    rich = "".join(t.text or "" for t in text.findall(".//a:t", _NS))
    return rich or _values(text, cells)[0]


def _chart(root, cells):
    plot = root.find("c:chart/c:plotArea", _NS)
    if plot is None or any(root.find("c:" + tag, _NS) is not None for tag in ("pivotSource", "externalData")):
        raise UnsupportedChart
    kinds = [n for n in plot if n.tag.endswith("Chart")]
    if len(kinds) != 1 or plot.find(".//c:logBase", _NS) is not None:
        raise UnsupportedChart
    graph, = kinds
    kind = graph.tag.removeprefix("{" + _NS["c"] + "}")
    if kind not in ("barChart", "lineChart", "areaChart", "scatterChart", "pieChart", "doughnutChart"):
        raise UnsupportedChart
    group = graph.find("c:grouping", _NS)
    if group is not None and group.get("val") == "stacked" and kind == "barChart":
        kind = "stackedBar"
    elif group is not None and group.get("val") not in ("standard", "clustered"):
        raise UnsupportedChart
    horizontal = graph.find("c:barDir[@val='bar']", _NS) is not None
    series = []
    labels = None
    sources = graph.findall("c:ser", _NS)
    if not 1 <= len(sources) <= len(_COLORS):
        raise UnsupportedChart
    for i, ser in enumerate(sources):
        scatter = kind == "scatterChart"
        data = ser.find("c:yVal" if scatter else "c:val", _NS)
        if data is None:
            raise UnsupportedChart
        values = [float(v) for v in _values(data, cells)]
        if any(not math.isfinite(v) or abs(v) > 1e100 for v in values):
            raise UnsupportedChart
        cats = ser.find("c:xVal" if scatter else "c:cat", _NS)
        names = _values(cats, cells) if cats is not None else [str(k + 1) for k in range(len(values))]
        if not all(names):
            raise UnsupportedChart
        if scatter:
            names = [float(n) for n in names]
            if cats is None or any(not math.isfinite(n) or abs(n) > 1e100 for n in names):
                raise UnsupportedChart
        if len(names) != len(values) or (labels is not None and names != labels):
            raise UnsupportedChart
        labels = names
        color = ser.find("c:spPr/a:solidFill/a:srgbClr", _NS)
        rgb = color.get("val", "") if color is not None else ""
        fill = "#" + rgb if re.fullmatch("[a-fA-F0-9]{6}", rgb) else _COLORS[i]
        series.append((_title(ser, cells) or f"Series {i + 1}", values, fill))
    title = _title(root.find("c:chart/c:title", _NS), cells)
    legend = root.find("c:chart/c:legend", _NS) is not None
    return _graphic(kind, title, labels, series, horizontal, legend)


def _graphic(kind, title, labels, series, horizontal, legend):
    """Fixed SVG vocabulary. The only workbook strings are escaped text and hex colours."""
    svg = ET.Element("svg", xmlns="http://www.w3.org/2000/svg", width="660", height="320",
                     viewBox="0 0 660 320")

    def draw(tag, **attrs):
        return ET.SubElement(svg, tag, {k.replace("_", "-"): f"{v:.3f}" if isinstance(v, float) else str(v)
                                       for k, v in attrs.items()})

    def text(x, y, label, size=13, anchor="middle", limit=24):
        label = " ".join(label.split())
        draw("text", x=x, y=y, font_family="Arial", font_size=size, text_anchor=anchor,
             fill="#23374B").text = label if len(label) <= limit else label[:limit - 1] + "…"

    draw("rect", x=1, y=1, width=658, height=318, fill="#FFFFFF", stroke="#D8DEE5")
    if title:
        text(330, 27, title, 18, limit=56)
    circular = kind in ("pieChart", "doughnutChart")
    keys = [(name, color) for name, _, color in series]
    if circular:
        if len(series) != 1 or len(labels) > len(_COLORS):
            raise UnsupportedChart
        keys = list(zip(labels, _COLORS))
    if legend:
        for i, (name, color) in enumerate(keys):
            y = 168 + (i - (len(keys) - 1) / 2) * 21
            draw("rect", x=529, y=y - 9, width=11, height=11, fill=color)
            text(545, y, name, anchor="start", limit=14)
    right = 514 if legend else 638
    if circular:
        values = series[0][1]
        total = sum(values)
        if min(values) < 0 or total <= 0:
            raise UnsupportedChart
        x, y, radius = right / 2, 170, 125
        angle = -math.pi / 2
        for value, color in zip(values, _COLORS):
            if not value:
                continue
            if value == total:
                draw("circle", cx=x, cy=y, r=radius, fill=color)
                break
            end = angle + math.tau * value / total
            path = (f"M{x} {y} L{x + radius * math.cos(angle):.3f} {y + radius * math.sin(angle):.3f} "
                    f"A{radius} {radius} 0 {int(value > total / 2)} 1 "
                    f"{x + radius * math.cos(end):.3f} {y + radius * math.sin(end):.3f} Z")
            draw("path", d=path, fill=color, stroke="white")
            angle = end
        if kind == "doughnutChart":
            draw("circle", cx=x, cy=y, r=65, fill="white")
    else:
        _cartesian(draw, text, right, labels, series, horizontal, kind)
    return ET.tostring(svg, encoding="utf-8")


def _scale(values, start, end):
    low, high = min(0, min(values)), max(0, max(values))
    span = high - low or 1
    if span < 1e-100:
        raise UnsupportedChart
    unit = 10 ** math.floor(math.log10(span / 5))
    step = next((s * unit for s in (1, 2, 2.5, 5) if s * unit >= span / 5), 10 * unit)
    lower, upper = math.floor(low / step), math.ceil(high / step)
    if lower == upper:
        upper += 1

    def position(value):
        ratio = (value / step - lower) / (upper - lower)
        return start + ratio * (end - start)

    return position, [i * step for i in range(lower, upper + 1)]


def _cartesian(draw, text, right, labels, series, horizontal, kind):
    left, top, bottom = (116 if horizontal else 78), 45, 284
    stacked = kind == "stackedBar"
    values = [v for _, data, _ in series for v in data]
    if stacked:
        # Positive and negative stacks start independently at zero.
        values = [sum(v for v in group if (v >= 0) == positive)
                  for group in zip(*(data for _, data, _ in series)) for positive in (True, False)]
    position, ticks = _scale(values, left, right) if horizontal else _scale(values, bottom, top)

    for tick in ticks:
        p = position(tick)
        color = "#C4CDD5" if tick else "#8795A3"
        if horizontal:
            draw("line", x1=p, x2=p, y1=top, y2=bottom, stroke=color)
            text(p, bottom + 21, f"{tick:.4g}", 12)
        else:
            draw("line", x1=left, x2=right, y1=p, y2=p, stroke=color)
            text(left - 8, p + 4, f"{tick:.4g}", 12, "end")
    if kind == "scatterChart":
        x_position, x_ticks = _scale(labels, left, right)
        for tick in x_ticks:
            text(x_position(tick), bottom + 21, f"{tick:.4g}", 12)
        for _, data, color in series:
            for x, y in zip(labels, data):
                draw("circle", cx=x_position(x), cy=position(y), r=3, fill=color)
        return
    slot = (bottom - top if horizontal else right - left) / len(labels)
    stride = max(1, math.ceil((18 if horizontal else 60) / slot))
    width = slot * .68 / (1 if stacked else len(series))
    for i, label in enumerate(labels):
        center = bottom - (i + .5) * slot if horizontal else left + (i + .5) * slot
        if i % stride == 0:
            if horizontal:
                text(left - 8, center + 4, label, 12, "end", 15)
            else:
                text(center, bottom + 21, label, 12, limit=max(4, int(slot * stride / 8)))
        if kind in ("lineChart", "areaChart"):
            continue
        totals = [0.0, 0.0]
        for j, (_, data, color) in enumerate(series):
            sign = int(data[i] >= 0)
            zero = position(totals[sign])
            p = position(totals[sign] + data[i])
            if stacked:
                totals[sign] += data[i]
            offset = center - width / 2 if stacked else center + (j - len(series) / 2) * width
            if horizontal:
                draw("rect", x=min(p, zero), y=offset, width=abs(p - zero), height=width, fill=color)
            else:
                draw("rect", x=offset, y=min(p, zero), width=width, height=abs(p - zero), fill=color)
    if kind in ("lineChart", "areaChart"):
        for _, data, color in series:
            points = [(left + (i + .5) * slot, position(v)) for i, v in enumerate(data)]
            path = " ".join(f"{x:.3f},{y:.3f}" for x, y in points)
            if kind == "areaChart":
                draw("polygon", points=f"{points[0][0]},{position(0)} {path} {points[-1][0]},{position(0)}",
                     fill=color, fill_opacity=.4)
            draw("polyline", points=path, stroke=color, stroke_width=2.5, fill="none")
            if len(points) <= 32:
                for x, y in points:
                    draw("circle", cx=x, cy=y, r=3, fill=color)


def _picture(frame, relationship):
    # Constant markup only. Preserve nonvisual identity and the enclosing cell anchor.
    picture = ET.fromstring(f"""
        <d:pic xmlns:d="{_NS['d']}" xmlns:a="{_NS['a']}" xmlns:r="{_R}">
          <d:nvPicPr><d:cNvPr/><d:cNvPicPr/></d:nvPicPr>
          <d:blipFill><a:blip/><a:stretch><a:fillRect/></a:stretch></d:blipFill>
          <d:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></d:spPr>
        </d:pic>""")
    identity = frame.find("d:nvGraphicFramePr/d:cNvPr", _NS)
    if identity is None or identity.get("hidden") in ("1", "true"):
        raise UnsupportedChart
    for attr in ("id", "name"):
        picture[0][0].set(attr, identity.attrib[attr])
    picture[1][0].set("{" + _R + "}embed", relationship)
    return picture


def _xml(root):
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def print_copy(package, refresh):
    """Return optional modified bytes and counts. Call only after original package checks."""
    from uuid import uuid4

    charts = {n for n in package.names if re.fullmatch(r"xl/charts/chart(?:Ex)?[0-9]+\.xml", n)}
    if not charts:
        return None, {}
    types = package.xml("[Content_Types].xml")
    cells = _Cells(package, refresh)
    changed = {}
    rendered = set()
    count = 0
    attempted = 0
    drawings = sorted(n for n in package.names if re.fullmatch(r"xl/drawings/drawing[0-9]+\.xml", n))
    for drawing in drawings:
        root = package.xml(drawing)
        folder, base = posixpath.split(drawing)
        rel_path = f"{folder}/_rels/{base}.rels"
        if rel_path not in package.names:
            continue
        rels = package.xml(rel_path)
        links = package.relations(drawing)
        before = count
        for anchor in root:
            frame = anchor.find("d:graphicFrame", _NS)
            if frame is None:
                continue
            chart = frame.find("a:graphic/a:graphicData/c:chart", _NS)
            if chart is None:
                continue
            source, kind = links.get(chart.get(_ID), ("", ""))
            if source not in charts or kind != _R + "/chart":
                continue
            if attempted >= _MAX_CHARTS:
                break
            attempted += 1
            uid = "preview" + uuid4().hex
            try:
                picture = _picture(frame, uid)
                graphic = _chart(package.xml(source), cells)
            except UnsupportedContent:
                raise
            except (KeyError, IndexError, TypeError, ValueError, OverflowError):
                # Never guess missing cells, use cached points or relax Calc settings.
                continue
            media = f"xl/media/{uid}.svg"
            changed[media] = graphic
            ET.SubElement(types, "{" + _BASE + "package/2006/content-types}Override",
                          PartName="/" + media, ContentType="image/svg+xml")
            ET.SubElement(rels, "{" + _BASE + "package/2006/relationships}Relationship",
                          Id=uid, Type=_R + "/image", Target=f"../media/{uid}.svg")
            anchor.insert(list(anchor).index(frame), picture)
            anchor.remove(frame)
            rendered.add(source)
            count += 1
        if before != count:
            changed[drawing] = _xml(root)
            changed[rel_path] = _xml(rels)
    stats = {"static_previews": count, "unsupported": len(charts - rendered)}
    if not changed:
        return None, stats
    changed["[Content_Types].xml"] = _xml(types)
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as out:
        for name in package.zip.namelist():
            if name not in changed:
                out.writestr(name, package.zip.read(name))
        for name, content in changed.items():
            out.writestr(name, content)
    return buffer.getvalue(), stats
