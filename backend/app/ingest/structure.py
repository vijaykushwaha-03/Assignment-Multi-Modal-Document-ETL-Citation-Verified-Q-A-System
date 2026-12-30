"""Whole-document stage: names, tables split across pages, facts and chunks.

Everything here is rebuilt from the saved pages, so it can run again after a page retry.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from psycopg import Connection

from .metrics import metric_key, normalise
from .tables import DASHES, find_unit_note

SCALES = {"thousands": Decimal(1000), "millions": Decimal(10**6), "billions": Decimal(10**9)}
_DATE = re.compile(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),?\s+((?:19|20)\d{2})")
_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_STATEMENT = re.compile(r"consolidated (statements? of (operations|income|earnings|cash flows)|balance sheets?)", re.I)
CHUNK_WORDS = 180


@dataclass
class TableRow:
    id: int
    page_no: int
    region_id: int
    bbox: list[float]
    title: str | None
    unit_note: str | None
    header_rows: int
    columns: list[float]
    cells: list[dict] = field(default_factory=list)
    continues: "TableRow | None" = None

    @property
    def head(self) -> "TableRow":
        return self.continues.head if self.continues else self


# ---------------------------------------------------------------- number parsing

def parse_number(raw: str) -> tuple[Decimal, bool] | None:
    """Returns (value as printed, is_percent), or None when it is not a number."""
    text = raw.strip().replace("−", "-")
    percent = text.endswith("%") or text.endswith("%)")
    core = re.sub(r"[$€£%\s,]", "", text)
    if core in DASHES or core.lower() == "nil":
        return Decimal(0), percent  # a dash means nil in financial statements
    negative = core.startswith("(") or core.startswith("-")
    core = core.strip("()-")
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", core):
        return None
    try:
        value = Decimal(core)
    except InvalidOperation:
        return None
    return (-value if negative else value), percent


def unit_and_scale(row_path: list[str], column_path: list[str], note: str | None, raw: str, table_has_dollar: bool) -> tuple[str, Decimal]:
    path = " ".join(row_path).lower()
    head = " ".join(column_path).lower()
    note = (note or "").lower()
    # "(In millions, except per share amounts)" above a column is a note, not a heading. A scale
    # printed for one column, such as "RSUs (in thousands)", replaces the one for the table.
    own = find_unit_note(head)
    if own:
        head = head.replace(own.lower(), " ")
        note = own.lower()
    # The first scale named is the general one: "In millions, except shares, which are in thousands".
    first = re.search(r"in (thousands|millions|billions)", note)
    main = SCALES[first.group(1)] if first else Decimal(1)
    if "%" in raw or "percent" in path or "% of" in path or re.search(r"\brate\b", path):
        return "percent", Decimal(1)
    # "Shares used in computing earnings per share" counts shares, although it says "per share".
    counts_shares = any(re.match(r"(number of |weighted[- ]average )?(basic |diluted |common )?shares\b", p.lower()) for p in row_path)
    if not counts_shares and (re.search(r"per (common |diluted |basic )?share", path) or "per share" in head or "per rsu" in head):
        return "USD/share", Decimal(1)
    if counts_shares or re.search(r"\bshares\b", path) or re.search(r"\b(shares|rsus|units)\b", head):
        special = re.search(r"shares[^,]*? in (thousands|millions)", note)
        return "shares", SCALES[special.group(1)] if special else main
    if table_has_dollar or main != 1 or "dollar" in note:
        return "USD", main
    return "number", Decimal(1)


def period_of(column_path: list[str], title: str | None) -> tuple[str, int, date | None, str] | None:
    """(label, fiscal year, period end, period type) from headings, else from a title with one date."""
    text = " ".join(column_path)
    if re.search(r"change|variance|increase|decrease|%", text, re.I):
        return None
    source = text if _YEAR.search(text) else (title or "")
    years = set(_YEAR.findall(source))
    if len(years) != 1:
        return None
    year = int(years.pop())
    end = None
    if m := _DATE.search(source):
        try:
            end = datetime.strptime(f"{m[1]} {m[2]} {m[3]}", "%B %d %Y").date()
        except ValueError:
            end = None
    quarter = re.search(r"three months|quarter|thirteen weeks", text, re.I)
    return m[0] if m else str(year), year, end, "quarter" if quarter else "year"


# ---------------------------------------------------------------- the stage

def build(conn: Connection, document_id: UUID) -> None:
    regions = conn.execute(
        "SELECT id, page_no, type, seq, bbox, text, method FROM regions WHERE document_id = %s ORDER BY page_no, seq", (document_id,)).fetchall()
    tables = _load_tables(conn, document_id)
    conn.execute("DELETE FROM extraction_issues WHERE document_id = %s AND stage = 'structure'", (document_id,))
    printed = [r for r in regions if r["method"] != "link"]
    company = _describe_document(conn, document_id, printed)
    _stitch(conn, document_id, tables, printed)
    _facts(conn, document_id, tables, company)
    _check_totals(conn, document_id, tables)
    _chunks(conn, document_id, regions, tables)


def _load_tables(conn, document_id) -> list[TableRow]:
    rows = conn.execute(
        "SELECT t.id, t.page_no, t.region_id, r.bbox, t.title, t.unit_note, t.header_rows, t.columns FROM document_tables t"
        " JOIN regions r ON r.id = t.region_id WHERE t.document_id = %s ORDER BY t.page_no, r.seq", (document_id,)).fetchall()
    tables = {r["id"]: TableRow(**r) for r in rows}
    for c in conn.execute(
            "SELECT c.id, c.table_id, c.row_no, c.col_no, c.row_path, c.column_path, c.raw_text FROM table_cells c"
            " JOIN document_tables t ON t.id = c.table_id WHERE t.document_id = %s ORDER BY c.table_id, c.row_no, c.col_no", (document_id,)):
        tables[c["table_id"]].cells.append(c)
    return list(tables.values())


def _issue(conn, document_id, page_no, type_, title, detail) -> None:
    conn.execute(
        "INSERT INTO extraction_issues (document_id, page_no, severity, type, title, detail, stage)"
        " VALUES (%s, %s, 'warning', %s, %s, %s, 'structure')", (document_id, page_no, type_, title, detail))


def _describe_document(conn, document_id, regions) -> str:
    """Company, fiscal year and title, read from the cover page of a 10-K."""
    doc = conn.execute("SELECT filename FROM documents WHERE id = %s", (document_id,)).fetchone()
    company = year = None
    early = [r for r in regions if r["page_no"] <= 20]
    for i, r in enumerate(early):
        text = r["text"]
        if company is None and (m := re.search(r"\(exact name of registrant", text, re.I)):
            before = text[:m.start()].strip() or next((p["text"].strip() for p in reversed(early[max(0, i - 3):i]) if len(p["text"].strip()) > 2), "")
            company = before.splitlines()[-1].strip()[-80:] if before else None
        if year is None and (m := re.search(r"for the (?:fiscal )?year ended\s*:?\s*[A-Za-z]+ \d{1,2}, ?((?:19|20)\d{2})", text, re.I)):
            year = int(m[1])
    if company and company.isupper():
        company = " ".join(w if w in {"AMD", "IBM", "INC."} and w != "INC." else w.capitalize() for w in company.split())
        company = re.sub(r"\.(\w)", lambda m: "." + m[1], company)
    name = company or re.sub(r"[-_]+", " ", doc["filename"].rsplit(".", 1)[0]).strip()
    title = f"Form 10-K {year}" if company and year else (f"Report {year}" if year else None)
    conn.execute("UPDATE documents SET company = %s, fiscal_year = %s, title = %s WHERE id = %s", (company, year, title, document_id))
    return name


def _stitch(conn, document_id, tables: list[TableRow], regions) -> None:
    conn.execute("UPDATE document_tables SET continues_id = NULL WHERE document_id = %s", (document_id,))
    body = {}
    for r in regions:
        if r["type"] != "figure" and not (len(r["text"]) < 120 and (r["bbox"][1] < 0.07 or r["bbox"][1] + r["bbox"][3] > 0.93)):
            body.setdefault(r["page_no"], []).append(r["id"])
    for a, b in zip(tables, tables[1:]):
        if b.page_no != a.page_no + 1 or not body.get(a.page_no) or not body.get(b.page_no):
            continue
        # The first table must end its page and the second must start the next one.
        if body[a.page_no][-1] != a.region_id or body[b.page_no][0] != b.region_id:
            continue
        aligned = len(a.columns) == len(b.columns) and all(abs(x - y) < 0.025 for x, y in zip(a.columns, b.columns))
        # A table with its own year headings is complete as it stands. Statements often have
        # neighbours with the same columns, so joining those would be a guess.
        if aligned and not _has_period(b):
            b.continues = a
            conn.execute("UPDATE document_tables SET continues_id = %s WHERE id = %s", (a.id, b.id))
            _issue(conn, document_id, b.page_no, "split_table", f"Table continues from page {a.page_no}",
                   "The two parts were joined because their columns line up. Check the rows if you rely on them.")
        elif _has_period(a) and not _has_period(b) and a.columns and b.columns and (
                len(a.columns) == len(b.columns) or abs(a.columns[-1] - b.columns[-1]) < 0.025):
            _issue(conn, document_id, b.page_no, "uncertain_join", f"Table may continue from page {a.page_no}",
                   "The columns only partly line up, so the two parts were kept separate.")


def _has_period(t: TableRow) -> bool:
    return any(_YEAR.search(h) for c in t.cells for h in c["column_path"])


def _facts(conn, document_id, tables: list[TableRow], company: str) -> None:
    conn.execute("DELETE FROM facts WHERE document_id = %s", (document_id,))
    rows = []
    for t in tables:
        head = t.head
        inherited = {c["col_no"]: c["column_path"] for c in head.cells if c["col_no"] and c["column_path"]} if head is not t else {}
        note, title = t.unit_note or head.unit_note, t.title or head.title
        dollar = any("$" in c["raw_text"] for c in t.cells + head.cells)
        primary = bool(_STATEMENT.search(title or "")) and not re.search("comprehensive|as follows|table", title or "", re.I)
        unread = 0
        for c in t.cells:
            if not c["col_no"] or c["row_no"] < t.header_rows or not c["row_path"]:
                continue
            path = c["column_path"] if any(_YEAR.search(h) for h in c["column_path"]) else (inherited.get(c["col_no"]) or c["column_path"])
            number = parse_number(c["raw_text"])
            if number is None:
                unread += bool(re.search(r"\d", c["raw_text"])) and not re.search(r"year|month|day", c["raw_text"])
                continue
            period = period_of(path, title)
            if period is None:
                continue
            unit, scale = unit_and_scale(c["row_path"], path, note, c["raw_text"], dollar)
            label, year, end, kind = period
            rows.append((document_id, c["id"], company, c["row_path"][-1], metric_key(c["row_path"], unit), label, year, end,
                         number[0] * scale, unit, scale, c["row_path"], path, kind, primary))
        if unread:
            _issue(conn, document_id, t.page_no, "unread_cells", f"{unread} table {'value' if unread == 1 else 'values'} could not be read as numbers",
                   "The original text is kept and can still be searched.")
    if rows:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO facts (document_id, cell_id, company, metric_raw, metric_key, period_label, fiscal_year, period_end, value,"
                " unit, scale, row_path, column_path, period_type, is_primary)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", rows)


def _check_totals(conn, document_id, tables: list[TableRow]) -> None:
    """Flag a "Total ..." row when no run of rows directly above it adds up to it.

    Only the clear case is checked: a heading "X:", at least two items, then "Total X".
    """
    for t in tables:
        rows: dict[int, dict[int, dict]] = {}
        for c in t.cells:
            if c["row_no"] >= t.header_rows:
                rows.setdefault(c["row_no"], {})[c["col_no"]] = c
        order = sorted(rows)
        for i, n in enumerate(order):
            label = rows[n].get(0)
            if not label or not label["raw_text"].lower().startswith("total "):
                continue
            items = []
            for m in reversed(order[:i]):
                above = rows[m].get(0)
                if above is None or len(rows[m]) == 1:
                    closed = bool(above) and "total " + normalise(above["raw_text"]) == normalise(label["raw_text"])
                    break
                items.append(rows[m])
            else:
                closed = False
            if not closed or len(items) < 2 or any(r[0]["raw_text"].lower().startswith("total") for r in items):
                continue
            for col, cell in rows[n].items():
                if col == 0 or "%" in cell["raw_text"] or re.search(r"average|life|rate|price|per\b", " ".join(cell["column_path"]), re.I):
                    continue  # averages and rates do not add up
                total = parse_number(cell["raw_text"])
                parts = [parse_number(r[col]["raw_text"]) if col in r else (Decimal(0), False) for r in items]
                if total is None or any(p is None or p[1] for p in parts):
                    continue
                difference = abs(sum(p[0] for p in parts) - total[0])
                if difference > max(Decimal(len(parts)), abs(total[0]) * Decimal("0.001")):
                    _issue(conn, document_id, t.page_no, "total_mismatch", f"Rows do not add up to “{label['raw_text'][:60]}”",
                           f"The rows differ from the printed total by {difference:,}. The table may have been read incorrectly.")
                    break


def _chunks(conn, document_id, regions, tables: list[TableRow]) -> None:
    old = {(*r["section_path"], r["text"]): r["embedding"] for r in conn.execute(
        "SELECT section_path, text, embedding::text AS embedding FROM chunks WHERE document_id = %s AND embedding IS NOT NULL", (document_id,))}
    conn.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
    by_region = {t.region_id: t for t in tables}
    pages = len({r["page_no"] for r in regions})
    shape = lambda text: re.sub(r"\d+", "#", text.strip().lower())
    in_margin = lambda r: r["bbox"][1] < 0.08 or r["bbox"][1] + r["bbox"][3] > 0.92
    seen = Counter(s for _, s in {(r["page_no"], shape(r["text"])) for r in regions if in_margin(r)})
    repeated = {s for s, n in seen.items() if n >= max(3, 0.2 * pages) and len(s) < 150}  # running headers and footers

    chunks: list[tuple[str, list[str], str, list[int]]] = []
    section: list[str] = []
    text: list[str] = []
    ids: list[int] = []

    def flush():
        if text:
            chunks.append(("prose", list(section), "\n".join(text), list(ids)))
            text.clear()
            ids.clear()

    for r in regions:
        if r["type"] == "figure":
            if r["method"] == "vision":  # a chart that was read. Others have no text of their own
                flush()
                chunks.append(("chart", list(section), r["text"], [r["id"]]))
            continue
        if not r["text"].strip() or (in_margin(r) and shape(r["text"]) in repeated):
            continue
        if r["type"] == "table":
            flush()
            t = by_region.get(r["id"])
            if t:
                chunks.append(("table_summary", list(section), _summary(t), [r["id"]]))
            continue
        if r["type"] == "heading":
            flush()
            section = (section[:1] + [r["text"]]) if section and not re.match(r"(item|part|note)\b", r["text"], re.I) else [r["text"]]
            continue
        words = len(r["text"].split())
        if ids and sum(len(x.split()) for x in text) + words > CHUNK_WORDS:
            flush()
        text.append(r["text"])
        ids.append(r["id"])
    flush()

    for seq, (kind, path, body, region_ids) in enumerate(chunks):
        row = conn.execute(
            "INSERT INTO chunks (document_id, seq, kind, section_path, text, embedding) VALUES (%s, %s, %s, %s, %s, %s::vector) RETURNING id",
            (document_id, seq, kind, path, body, old.get((*path, body)))).fetchone()
        conn.execute("INSERT INTO chunk_regions (chunk_id, region_id) SELECT %s, unnest(%s::bigint[])", (row["id"], region_ids))


def _summary(t: TableRow) -> str:
    """What the table is about: title, headings and row labels. Values are looked up exactly instead."""
    heads = list(dict.fromkeys(h for c in t.head.cells for h in c["column_path"]))
    labels = list(dict.fromkeys(c["raw_text"] for c in t.cells if c["col_no"] == 0 and c["row_no"] >= t.header_rows))
    text = f"Table: {t.title or t.head.title or 'untitled'}\nColumns: {', '.join(heads)}\nRows: {'; '.join(labels)}"
    return " ".join(text.split(" ")[:260])
