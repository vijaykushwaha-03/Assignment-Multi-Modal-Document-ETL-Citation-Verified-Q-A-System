"""Find tables from word positions.

Financial tables often have no ruling lines, but their numbers share a right edge. So a table
is a run of rows that have a label on the left and values lined up in columns on the right.
"""

import re
from dataclasses import dataclass, field

DASHES = {"-", "–", "—", "―"}
_NUMBER = re.compile(r"^[$€£]?\(?[-−]?[$€£]?\(?(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?\)?%?\)?$")
_N = r"[-−+]?\d[\d,]*(?:\.\d+)?%?"
# Values in research tables: "1.2 ± 0.3", "12 (34.5%)", "0.98 (0.87-1.10)", "0.31–2.27", "<0.001", each perhaps with a note mark.
_COMPOUND = re.compile(rf"^(?:[<>≤≥]\s*{_N}|\d+\.\d+\s*[-–−]\s*\d+\.\d+|{_N}\s*(?:±|\+/-)\s*{_N}|(?!(?:19|20)\d{{2}}\b){_N}\s*[(\[]\s*{_N}(?:\s*(?:[-–−,;]|to)\s*{_N})?\s*[)\]])\s*[*†‡§a-d]{{0,3}}$")
_YEAR = re.compile(r"^(19|20)\d{2}$")
_NOT_MEANINGFUL = {"nm", "n/m", "n/a", "na", "nil", "*", "**"}
_BULLETS = {"•", "▪", "●", "o", "·", "◦"}


@dataclass
class Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    size: float = 10.0
    bold: bool = False
    conf: float = 1.0
    method: str = "text_layer"

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2


@dataclass
class Segment:
    """Neighbouring words with no large gap between them."""

    words: list[Word]

    @property
    def text(self) -> str:
        return join_words(self.words)

    @property
    def x0(self) -> float:
        return self.words[0].x0

    @property
    def x1(self) -> float:
        return self.words[-1].x1

    @property
    def center(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def box(self) -> tuple[float, float, float, float]:
        return union(self.words)


@dataclass
class Row:
    segments: list[Segment]

    @property
    def words(self) -> list[Word]:
        return [w for s in self.segments for w in s.words]

    @property
    def y0(self) -> float:
        return min(w.y0 for w in self.words)

    @property
    def y1(self) -> float:
        return max(w.y1 for w in self.words)

    @property
    def height(self) -> float:
        heights = sorted(w.y1 - w.y0 for w in self.words)
        return heights[len(heights) // 2]

    def split(self) -> tuple[list[Segment], list[Segment]]:
        """(label segments, trailing value segments)."""
        i = len(self.segments)
        while i > 0 and is_value(self.segments[i - 1].text):
            i -= 1
        return self.segments[:i], self.segments[i:]


@dataclass
class Cell:
    row: int
    col: int
    text: str
    box: tuple[float, float, float, float]
    row_path: list[str] = field(default_factory=list)
    column_path: list[str] = field(default_factory=list)


@dataclass
class Table:
    cells: list[Cell]
    words: list[Word]
    header_rows: int
    columns: list[float]  # right edge of each value column, used to match continuations
    unit_note: str | None = None
    title: str | None = None

    @property
    def box(self) -> tuple[float, float, float, float]:
        return union(self.words)


def union(items) -> tuple[float, float, float, float]:
    return (min(i.x0 for i in items), min(i.y0 for i in items), max(i.x1 for i in items), max(i.y1 for i in items))


def join_words(words: list[Word]) -> str:
    text = " ".join(w.text for w in words)
    text = re.sub(r"([$€£])\s+(?=[\d(.\-–—])", r"\1", text)
    return re.sub(r"(?<=[\d)])\s+(?=[)%])", "", text)


def is_value(text: str) -> bool:
    text = text.strip()
    if text in DASHES or text.lstrip("$€£ ") in DASHES or text.lower() in _NOT_MEANINGFUL:
        return True
    if re.fullmatch(r"[$€£]?[–—-]\s*%", text) or re.fullmatch(r"\d+(\.\d+)? (years?|months?|days)", text):
        return True
    return (bool(_NUMBER.match(text)) and any(c.isdigit() for c in text)) or bool(_COMPOUND.match(text))


def is_year(text: str) -> bool:
    return bool(_YEAR.match(text.strip()))


def build_rows(words: list[Word]) -> list[Row]:
    lines: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (w.yc, w.x0)):
        if lines:
            last = lines[-1]
            center = sum(x.yc for x in last) / len(last)
            if abs(w.yc - center) < 0.45 * max(4.0, min(w.y1 - w.y0, last[0].y1 - last[0].y0)):
                last.append(w)
                continue
        lines.append([w])
    return [Row(_segments(sorted(line, key=lambda w: w.x0))) for line in lines]


def _segments(words: list[Word]) -> list[Segment]:
    groups: list[list[Word]] = []
    for w in words:
        if groups:
            prev = groups[-1][-1]
            gap = w.x0 - prev.x1
            size = max(5.0, min(w.y1 - w.y0, prev.y1 - prev.y0))
            opens = join_words(groups[-1]) in {"$", "€", "£", "$(", "("}
            closes = w.text in {")", "%", ")%", "%)"}
            starts_amount = w.text in {"$", "€", "£", "$("}  # belongs to the number after it
            if (opens and gap < 12 * size) or (closes and gap < 1.5 * size) or (gap < 0.85 * size and not (starts_amount and is_value(join_words(groups[-1])))):
                groups[-1].append(w)
                continue
        groups.append([w])
    out = []
    for g in groups:
        # "2022 2021 2020" set tightly is three headers, not one.
        if len(g) > 1 and all(is_year(w.text) for w in g):
            out += [Segment([w]) for w in g]
        else:
            out.append(Segment(g))
    return out


def _is_header(row: Row) -> bool:
    """Column headings: at least one year on its own and no other number."""
    values = [s.text for s in row.segments if is_value(s.text)]
    return any(is_year(v) for v in values) and all(is_year(v) for v in values)


def _is_data(row: Row) -> bool:
    labels, values = row.split()
    if not values or _is_header(row):
        return False
    if labels and labels[0].text in _BULLETS:
        return False
    # A page number or list number standing alone is not a table row.
    return bool(labels) or len(values) > 1 or "," in values[0].text or "$" in values[0].text


def find_tables(rows: list[Row]) -> list[tuple[int, int, Table]]:
    """Returns (first row, last row, table). Row indexes include header rows."""
    found, i = [], 0
    while i < len(rows):
        if not _is_data(rows[i]):
            i += 1
            continue
        members, last, j = [i], i, i + 1
        while j < len(rows):
            gap = rows[j].y0 - rows[j - 1].y1
            if gap > 3.2 * rows[j].height or _is_header(rows[j]):
                break
            if _is_data(rows[j]) and _same_columns(rows, members, j):
                members.append(j)
                last = j
            elif not _is_section(rows[j], rows, members):
                break
            j += 1
        table_start = i
        if len(members) >= 2:
            top = _header_start(rows, i, found[-1][1] + 1 if found else 0)
            table = _build(rows, top, i, last)
            if table:
                found.append((top, last, table))
                table_start = last
        i = max(table_start + 1, i + 1)
    return found


def looks_missed(rows: list[Row], found: list[tuple[int, int, Table]], scanned: bool) -> bool:
    """True if some rows look like a table but were not saved as one. Their text is kept as lines."""
    inside = {k for top, last, _ in found for k in range(top, last + 1)}
    # OCR damages numbers, so on a scan any digit counts. On a digital page, dates and names do not.
    numeric = (lambda t: any(c.isdigit() for c in t)) if scanned else (lambda t: is_value(t) and any(c.isdigit() for c in t))
    longest, total, run = 0, 0, []
    for k, row in enumerate(rows):
        starts = [] if k in inside else [s.x0 for s in row.segments]
        if len(starts) >= 3 and any(numeric(s.text) for s in row.segments):
            lined_up = not run or sum(any(abs(x - y) < 12 for y in run[-1]) for x in starts) >= 2
            run = [*run, starts] if lined_up else [starts]
            longest, total = max(longest, len(run)), total + 1
        elif len(starts) != 1:
            run = []
    pieces = sum(a[1] + 6 >= b[0] for a, b in zip(found, found[1:]))  # one table that was read in several parts
    return longest >= 4 or (scanned and (total >= 2 or pieces >= 2))


def _value_left(rows: list[Row], members: list[int]) -> float:
    return min(rows[m].split()[1][0].x0 for m in members)


def _same_columns(rows: list[Row], members: list[int], j: int) -> bool:
    values = rows[j].split()[1]
    if rows[members[0]].split()[1][0].x0 > values[-1].x1:
        return False
    spans = [(s.x0, s.x1) for m in members[-6:] for s in rows[m].split()[1]]
    return any(s.x0 <= b + 4 and s.x1 >= a - 4 for s in values for a, b in spans)


def _is_section(row: Row, rows: list[Row], members: list[int]) -> bool:
    """A label-only row inside a table, such as "Operating expenses:"."""
    left = _value_left(rows, members)
    text = " ".join(s.text for s in row.segments)
    return len(row.segments) == 1 and row.segments[0].x0 < left and row.segments[0].x1 < left + 25 and len(text) < 160


def _header_start(rows: list[Row], first: int, floor: int) -> int:
    """Walk upwards over heading rows that sit above the value columns."""
    values = rows[first].split()[1]
    left, right = values[0].x0 - 30, values[-1].x1 + 30
    top = first
    for k in range(first - 1, max(floor, first - 7) - 1, -1):
        row = rows[k]
        over = [s for s in row.segments if s.center > left and s.x1 < right + 20]
        dated = len(over) == len(row.segments) and any(re.search(r"\b(19|20)\d{2}\b", s.text) for s in over)
        if rows[k + 1].y0 - row.y1 > (3.0 if dated or len(over) > 1 else 1.6) * max(row.height, 8):
            break
        if over:
            wide = any(s.x0 < left - 20 and s.x1 > left + 40 for s in row.segments)
            if wide or _is_data(row):
                break
            top = k
        elif len(row.segments) == 1 and row.segments[0].x1 < left + 30 and k > first - 3:
            continue  # a section label between the headings and the first data row
        else:
            break
    return top


def _columns(rows: list[Row], first: int, last: int) -> list[tuple[float, float]]:
    """Merge the x-ranges of all values into columns. Right edges decide ties."""
    clusters: list[list[float]] = []  # x0, x1, count, sum of right edges
    segments = [s for r in rows[first:last + 1] if _is_data(r) for s in r.split()[1]]
    for s in sorted(segments, key=lambda s: s.x1):
        edge = s.words[-1].x1 - (3 if s.text.endswith((")", "%")) else 0)
        start = next((w.x0 for w in s.words if any(c.isdigit() for c in w.text)), s.x0)
        if clusters:
            c = clusters[-1]
            if edge - c[3] / c[2] < 9 or start < c[1] - 6:
                c[0], c[1], c[2], c[3] = min(c[0], start), max(c[1], s.x1), c[2] + 1, c[3] + edge
                continue
        clusters.append([start, s.x1, 1, edge])
    return [(c[0], c[1]) for c in clusters]


def _nearest(columns: list[tuple[float, float]], seg: Segment) -> int:
    return min(range(len(columns)), key=lambda c: abs(columns[c][1] - seg.x1))


def _header_paths(rows: list[Row], columns: list[tuple[float, float]]) -> tuple[list[list[str]], list[str]]:
    """Heading text for each column, plus label-side text such as "(In millions)"."""
    paths: list[list[str]] = [[] for _ in columns]
    notes: list[str] = []
    left = columns[0][0] - 40
    for row in rows:
        heads = [s for s in row.segments if s.center > left]
        notes += [s.text for s in row.segments if s.center <= left]
        if not heads:
            continue
        dated = any(re.search(r"\b(19|20)\d{2}\b", s.text) for s in heads)
        spans = len(columns) % len(heads) == 0 or dated  # for example 2 dates over 6 columns
        for c, (a, b) in enumerate(columns):
            if len(heads) < len(columns):
                if not spans and not any(s.x0 < b + 6 and s.x1 > a - 6 for s in heads):
                    continue
                seg = min(heads, key=lambda s: max(0.0, max(s.x0 - b, a - s.x1)) + 0.01 * abs(s.center - (a + b) / 2))
            else:
                seg = min(heads, key=lambda s: abs(s.center - (a + b) / 2))
            paths[c].append(seg.text)
    return paths, notes


def _build(rows: list[Row], top: int, first: int, last: int) -> Table | None:
    columns = _columns(rows, first, last)
    if not columns:
        return None
    # Section labels may sit between the headings and the first data row.
    label_limit = columns[0][0] - 12
    body_start = first
    for k in range(first - 1, top - 1, -1):
        if all(s.x1 < label_limit and s.x0 < label_limit - 60 for s in rows[k].segments) and not re.match(r"\(?in (mil|thou|bil)", rows[k].segments[0].text, re.I):
            body_start = k
        else:
            break
    paths, notes = _header_paths(rows[top:body_start], columns)

    cells: list[Cell] = []
    for r, row in enumerate(rows[top:body_start]):
        used: dict[int, Segment] = {}
        for s in row.segments:
            col = 0 if s.center <= columns[0][0] - 40 else 1 + min(
                range(len(columns)), key=lambda c: abs((columns[c][0] + columns[c][1]) / 2 - s.center))
            used[col] = Segment(used[col].words + s.words) if col in used else s
        cells += [Cell(r, c, s.text, s.box) for c, s in sorted(used.items())]

    header_rows = body_start - top
    sections: list[tuple[float, str]] = []
    pending: list[Word] = []  # first line of a label that wraps onto the next row
    r = header_rows
    body = rows[body_start:last + 1]
    for k, row in enumerate(body):
        labels, values = row.split() if _is_data(row) else (row.segments, [])
        label_words = [w for s in labels for w in s.words]
        text = join_words(pending + label_words)
        x0 = pending[0].x0 if pending else (label_words[0].x0 if label_words else 0.0)
        if not values:
            following = body[k + 1] if k + 1 < len(body) else None
            if following and _wraps(row, following, text):
                pending += label_words
                continue
            while sections and sections[-1][0] >= x0 - 1:
                sections.pop()
            path = [s[1] for s in sections]
            cells.append(Cell(r, 0, text, union(pending + label_words), path + [text]))
            sections.append((x0, text))
            pending, r = [], r + 1
            continue
        while sections and label_words and sections[-1][0] > x0 + 1:
            sections.pop()
        path = [s[1] for s in sections] + ([text] if text else [])
        if label_words or pending:
            cells.append(Cell(r, 0, text, union(pending + label_words), path))
        taken: set[int] = set()
        for s in values:
            c = _nearest(columns, s)
            if c in taken:  # two values in one column: keep both, never drop one
                free = [i for i in range(len(columns)) if i not in taken]
                if not free:
                    continue
                c = min(free, key=lambda i: abs(columns[i][1] - s.x1))
            taken.add(c)
            cells.append(Cell(r, c + 1, s.text, s.box, path, paths[c]))
        pending, r = [], r + 1

    words = [w for row in rows[top:last + 1] for w in row.words]
    note = next((n for t in notes + [t for p in paths for t in p] if (n := find_unit_note(t))), None)
    return Table(cells, words, header_rows, [c[1] for c in columns], note)


def _wraps(row: Row, following: Row, text: str) -> bool:
    if text.endswith(":") or not following.segments:
        return False
    close = following.y0 - row.y1 < 0.35 * row.height
    first = following.segments[0]
    starts_lower = first.text[:1].islower() or first.text[:1] in "(&"
    deeper = first.x0 > row.segments[0].x0 + 3
    return close and not is_value(first.text) and (starts_lower or (deeper and len(text) > 40))


def find_unit_note(text: str) -> str | None:
    m = re.search(r"\(?\s*(?:u\.s\. )?(?:dollars |amounts |shares |\$ )?in (?:millions|thousands|billions)[^)]{0,160}\)?", text, re.I)
    return m.group(0).strip() if m else None
