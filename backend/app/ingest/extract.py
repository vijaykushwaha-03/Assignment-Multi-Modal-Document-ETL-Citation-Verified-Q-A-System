"""Turn one PDF page into ordered regions with boxes. Uses no network and no database."""

import re
from dataclasses import dataclass, field
from statistics import median

import pymupdf

from . import figures, ocr
from .tables import Row, Table, Word, build_rows, find_tables, find_unit_note, join_words, looks_missed, union

MIN_OCR_CONFIDENCE = 0.80
_FLAGS = pymupdf.TEXTFLAGS_WORDS

Box = tuple[float, float, float, float]


@dataclass
class Region:
    type: str  # heading, text, table, figure
    box: Box  # page points: x0, y0, x1, y1
    text: str
    method: str = "text_layer"
    confidence: float | None = None
    table: Table | None = None


@dataclass
class Issue:
    type: str
    title: str
    detail: str = ""
    severity: str = "warning"
    retryable: bool = False


@dataclass
class PageContent:
    kind: str
    width: float
    height: float
    regions: list[Region] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def normalise(self, box: Box) -> list[float]:
        """Page points to {x, y, width, height} fractions, clipped to the page."""
        x0, x1 = (min(max(v / self.width, 0.0), 1.0) for v in (box[0], box[2]))
        y0, y1 = (min(max(v / self.height, 0.0), 1.0) for v in (box[1], box[3]))
        x0, y0 = min(x0, 0.999), min(y0, 0.999)
        return [x0, y0, max(x1 - x0, 0.0005), max(y1 - y0, 0.0005)]


def extract_page(page: pymupdf.Page, correct_ocr=None, read_figure=None) -> PageContent:
    """`correct_ocr(png, lines)` may re-read doubtful OCR lines and returns {index: text}.
    `read_figure(png)` may describe a picture and returns a Figure, or None when it could not be read."""
    content = PageContent("digital", page.rect.width, page.rect.height)
    words = _text_layer(page)
    chars = sum(len(w.text) for w in words)
    broken = sum(w.text.count("\ufffd") for w in words)
    images = [pymupdf.Rect(i["bbox"]) * page.rotation_matrix for i in page.get_image_info()]
    covered = max((abs(r & page.rect) / abs(page.rect) for r in images), default=0.0)
    needs_ocr = (chars < 40 and (covered > 0.3 or len(page.get_drawings()) > 50)) or broken > 0.2 * max(chars, 1)

    if needs_ocr:
        content.kind = "scanned"
        words, issues = ocr.read_page(page, MIN_OCR_CONFIDENCE, correct_ocr)
        content.issues += [Issue(**i) for i in issues]
        if not words:
            content.issues.append(Issue("no_text", "No text found on this scanned page", "Open the page to check it.", retryable=True))
    elif chars == 0 and images:
        content.issues.append(Issue("no_text", "Page has a picture but no text", "Open the page to check it."))

    missed = False
    for zone in _zones(words, content.width):
        regions, unsure = _zone_regions(zone, content.kind == "scanned")
        content.regions += regions
        missed = missed or unsure
    if missed:
        content.issues.append(Issue("table_unsure", "A table may not have been recognised",
                                    "Its text is saved and can be searched, but its rows and columns are not. Open the page to check its figures."))
    if content.kind == "digital":
        content.regions += _figures(page, images, content, read_figure)
    _check_nothing_lost(words, content)
    _add_links(page, words, content)
    return content


def _add_links(page: pymupdf.Page, words: list[Word], content: PageContent) -> None:
    """Save the address behind clickable text, such as "Portfolio". The page itself never prints it."""
    found: dict[str, tuple[list[str], Box]] = {}
    for link in page.get_links():
        uri = (link.get("uri") or "").strip()
        if not re.match(r"https?://[^\s]+$", uri) or len(uri) > 1000:
            continue
        r = (pymupdf.Rect(link["from"]) * page.rotation_matrix) & page.rect
        if r.is_empty:
            continue
        inside = [w for w in words if r.x0 <= (w.x0 + w.x1) / 2 <= r.x1 and r.y0 <= w.yc <= r.y1]
        label = join_words(sorted(inside, key=lambda w: (round(w.yc / 4), w.x0)))
        labels, _ = found.setdefault(uri, ([], tuple(r)))  # a link over two lines is stored as two
        if label and label not in labels:
            labels.append(label)
    printed = "".join(w.text for w in words)
    for uri, (labels, box) in sorted(found.items(), key=lambda f: (f[1][1][1], f[1][1][0])):
        if uri.split("://")[1].rstrip("/") in printed:
            continue
        x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        # Next to the text it belongs to, so both end up in the same passage.
        near = [i for i, g in enumerate(content.regions) if g.type != "figure" and g.box[0] - 2 <= x <= g.box[2] + 2 and g.box[1] - 2 <= y <= g.box[3] + 2]
        at = near[-1] + 1 if near else len(content.regions)
        while at < len(content.regions) and content.regions[at].method == "link":
            at += 1
        content.regions.insert(at, Region("text", box, f"Link: {' '.join(labels) or 'picture'}: {uri}", "link"))


def _text_layer(page: pymupdf.Page) -> list[Word]:
    style: dict[tuple[int, int], tuple[float, bool]] = {}
    for block in page.get_text("dict", flags=_FLAGS)["blocks"]:
        for n, line in enumerate(block.get("lines", [])):
            spans = [s for s in line["spans"] if s["text"].strip()]
            if spans:
                bold = all(s["flags"] & 16 or "bold" in s["font"].lower() for s in spans)
                style[block["number"], n] = (max(s["size"] for s in spans), bold)
    words = []
    for x0, y0, x1, y1, text, block, line, _ in page.get_text("words", flags=_FLAGS):
        size, bold = style.get((block, line), (y1 - y0, False))
        r = pymupdf.Rect(x0, y0, x1, y1) * page.rotation_matrix
        text = text.replace("\u00a0", " ").replace("\u200b", "").strip()
        if text:
            words.append(Word(text, r.x0, r.y0, r.x1, r.y1, size, bold))
    return words


def _zones(words: list[Word], width: float) -> list[list[Word]]:
    """Split two-column pages at the gutter, so columns are read one after the other."""
    rows = build_rows(words)
    if len(rows) < 20:
        return [words]
    best = None
    for step in range(40, 61, 2):
        x = width * step / 100
        crossing = {id(r) for r in rows if any(s.x0 < x < s.x1 for s in r.segments)}
        two_sided = [r for r in rows if id(r) not in crossing and r.segments[0].x1 <= x <= r.segments[-1].x0]
        if len(crossing) <= 0.2 * len(rows) and len(two_sided) >= 12 and (best is None or len(crossing) < best[0]):
            best = (len(crossing), x, crossing, two_sided)
    if not best:
        return [words]
    _, x, crossing, two_sided = best
    # Prose on both sides means columns. Numbers on the right mean a table.
    right = [w.text for r in two_sided for w in r.words if w.x0 >= x]
    wordy = sum(t[:1].isalpha() for t in right) / max(len(right), 1)
    if wordy < 0.7 or len(right) < 4 * len(two_sided):
        return [words]
    middle = median(r.y0 for r in two_sided)
    top = [w for r in rows if id(r) in crossing and r.y0 < middle for w in r.words]
    bottom = [w for r in rows if id(r) in crossing and r.y0 >= middle for w in r.words]
    rest = [w for r in rows if id(r) not in crossing for w in r.words]
    return [z for z in (top, [w for w in rest if w.x0 < x], [w for w in rest if w.x0 >= x], bottom) if z]


def _zone_regions(words: list[Word], scanned: bool) -> tuple[list[Region], bool]:
    """The regions, and whether some rows look like a table that was not recognised."""
    rows = build_rows(words)
    if not rows:
        return [], False
    body = median(w.size for w in words)
    regions: list[Region] = []
    start = 0
    tables = find_tables(rows)
    for first, last, table in tables:
        regions += _prose(rows[start:first], body)
        _describe(table, regions)
        regions.append(Region("table", table.box, table_text(table), *_quality(table.words), table=table))
        start = last + 1
    return regions + _prose(rows[start:], body), looks_missed(rows, tables, scanned)


def _describe(table: Table, before: list[Region]) -> None:
    """Take the title and unit note from the text just above the table."""
    y = table.box[1]
    near = [r for r in before[-5:] if r.type != "table" and y - r.box[3] < 110]
    if table.unit_note is None:
        table.unit_note = next((n for r in reversed(near) if (n := find_unit_note(r.text[-300:]))), None)
    names = [r.text.replace(find_unit_note(r.text) or "\0", "").strip() for r in near if r.type == "heading"]
    names = [n for n in names if len(n) > 2]
    lead = [r.text for r in near if r.type == "text" and r.text.rstrip().endswith(":")]
    scanned = any(w.method != "text_layer" for w in table.words)
    if (names or lead) and not (scanned and near[-1].type == "text"):
        table.title = " | ".join(names[-2:] or [re.split(r"(?<=[a-z]\.) ", lead[-1])[-1][:300]])
        return
    # Scans have no bold text, so a caption looks like any other short line just above the table.
    caption, edge = [], y
    for r in reversed(near):
        if r.type != "text" or len(r.text) > 160 or r.text.rstrip().endswith(".") or edge - r.box[3] > 1.5 * max(table.words[0].y1 - table.words[0].y0, 8):
            break
        caption.insert(0, r.text)
        edge = r.box[1]
    if caption or names:
        table.title = " | ".join([*names[-1:], *([" ".join(caption)[-300:]] if caption else [])])


def _prose(rows: list[Row], body: float) -> list[Region]:
    groups: list[list[Row]] = []
    for row in (part for whole in rows for part in _side_by_side(whole)):
        words = row.words
        bullet = re.match(r"^([•▪●·◦]|\(?[a-z0-9]{1,2}[.)])$", words[0].text)
        home = None
        for group in reversed(groups[-6:]):
            prev = group[-1]
            overlaps = words[0].x0 < prev.words[-1].x1 and words[-1].x1 > prev.words[0].x0
            same = _is_bold(row) == _is_bold(prev) and abs(words[0].size - prev.words[0].size) < max(1, 0.15 * body)
            if overlaps:
                if same and not bullet and -2 < row.y0 - prev.y1 < 0.55 * max(row.height, 6):
                    home = group
                break
        if home:
            home.append(row)
        else:
            groups.append([row])
    out = []
    for g in groups:
        words = [w for r in g for w in r.words]
        text = " ".join(join_words(r.words) for r in g)
        text = re.sub(r"(?<=[a-z])- (?=[a-z])", "-", text)
        prominent = all(_is_bold(r) for r in g) or min(w.size for w in words) > body * 1.12
        heading = prominent and len(text) < 160 and len(g) <= 3 and any(c.isalpha() for c in text) and not text.endswith((".", ",", ";"))
        out.append(Region("heading" if heading else "text", union(words), text, *_quality(words)))
    return out


def _side_by_side(row: Row) -> list[Row]:
    """Text on one line but far apart belongs to different columns."""
    parts: list[Row] = []
    for seg in row.segments:
        if parts and seg.x0 - parts[-1].segments[-1].x1 < 2.5 * max(row.height, 6):
            parts[-1].segments.append(seg)
        else:
            parts.append(Row([seg]))
    return parts


def _is_bold(row: Row) -> bool:
    return all(w.bold for w in row.words)


def _quality(words: list[Word]) -> tuple[str, float | None]:
    methods = {w.method for w in words}
    if methods == {"text_layer"}:
        return "text_layer", None
    return ("vision" if "vision" in methods else "ocr"), round(sum(w.conf for w in words) / len(words), 3)


def _figures(page: pymupdf.Page, images: list[pymupdf.Rect], content: PageContent, read_figure) -> list[Region]:
    """Every chart is either read or reported. Photos and logos are kept as figures without text."""
    out = []
    if sum(len(x.text) for x in content.regions) > 200:  # a scan with hidden text: the picture is the page itself
        images = [r for r in images if abs(r & page.rect) < 0.85 * abs(page.rect)]
    for box in figures.find(page, images, [x.box for x in content.regions if x.type == "table" and any(c.isalpha() for c in x.text)]):
        below = [x for x in content.regions if x.type != "table" and 0 <= x.box[1] - box.y1 < 40 and len(x.text) < 300]
        caption = below[0].text if below else ""
        near = box + (-70, -30, 70, 30)
        for x in content.regions:  # the numbers along an axis line up like a table, but have no labels
            if x.type == "table" and near.contains(pymupdf.Rect(x.box)) and not any(c.isalpha() for c in x.text):
                x.type, x.table = "text", None
        figure = read_figure(figures.picture(page, box)) if read_figure else None
        if figure is None:
            content.issues.append(Issue("chart_unread", "A chart or picture was not read", "The AI service could not read it now. Retry the page later. The text on the page is saved.",
                                        retryable=True))
            out.append(Region("figure", tuple(box), caption))
        elif figure.kind == "other":
            out.append(Region("figure", tuple(box), caption))
        else:
            out.append(Region("figure", tuple(box), figures.as_text(figure, caption), "vision"))
            if figure.kind == "chart" and not figure.values_printed:
                content.issues.append(Issue("chart_read", "Chart values are approximate", "The AI read them from the picture. Compare them with the chart if you rely on them."))
    return out


def _check_nothing_lost(words: list[Word], content: PageContent) -> None:
    kept = sum(len(w) for r in content.regions if r.type != "figure" for w in r.text.split())
    total = sum(len(w.text) for w in words)
    if total > 50 and kept < 0.95 * total:
        content.issues.append(Issue("lost_text", "Some text may be missing", f"{100 * kept / total:.0f}% of the characters on this page were saved.", retryable=True))


def table_text(table: Table) -> str:
    rows: dict[int, dict[int, str]] = {}
    for c in table.cells:
        rows.setdefault(c.row, {})[c.col] = c.text
    width = max(c.col for c in table.cells) + 1
    return "\n".join(" | ".join(row.get(i, "") for i in range(width)) for _, row in sorted(rows.items()))
