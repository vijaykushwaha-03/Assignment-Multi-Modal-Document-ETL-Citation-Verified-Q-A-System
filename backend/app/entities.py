"""What was extracted from one document, each item with the place it was read from."""

import re
from collections import Counter
from uuid import UUID

from psycopg import Connection

from .ingest.metrics import METRICS

MAX_ORGANISATIONS = 30

_WORD = r"(?:[a-z]|\d+)?[A-Z][\w.'\u2019&-]*"
_NAME = re.compile(
    rf"(?<![\w.&'\u2019-])((?:Bank of )?{_WORD}(?: (?:& )?(?:{_WORD}|\({_WORD}\))){{0,6}}?),? "
    r"(Co\.,? (?:Ltd\b\.?|Limited\b|Inc\b\.?)|(?:Inc|INC|Corp|Ltd)\b\.?|Incorporated\b|Corporation\b|LLC\b|Limited\b|L\.P\.|plc\b|N\.A\.|GmbH\b|AG\b)"
    r"(?! (?:Law|Act|Code|Liability|Partnership|Warranty)\b)")
# Capitalised only because they start a sentence or are a job title before the name.
_LEADING = set("a an and among as at before between both by for former from in into of on our since the these this to under we when with "
               "note exhibit copyright president chairman chair director directors officer secretary shareholders stockholders "
               "ltd. inc. corp. llc co. bhd.".split())  # or the end of the name before
_CHART = re.compile(r"(?:(Chart|Diagram): )?(.*?)(?: \(([^()]*, values are [^()]*)\))?")


def list_entities(conn: Connection, document_id: UUID) -> dict | None:
    if conn.execute("SELECT 1 FROM documents WHERE id = %s", (document_id,)).fetchone() is None:
        return None
    return {"tables": _tables(conn, document_id), "charts": _charts(conn, document_id),
            "metrics": _metrics(conn, document_id), "organisations": _organisations(conn, document_id)}


def _item(name: str, detail: str, row: dict) -> dict:
    return {"name": name, "detail": detail, "page": row["page_no"], "box": row["bbox"]}


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _tables(conn: Connection, document_id: UUID) -> list[dict]:
    rows = conn.execute(
        """
        SELECT t.title, t.page_no, r.bbox, p.page_no AS continues, COALESCE(c.n, 0) AS n
        FROM document_tables t
        JOIN regions r ON r.id = t.region_id
        LEFT JOIN document_tables p ON p.id = t.continues_id
        LEFT JOIN (SELECT c.table_id, count(DISTINCT c.row_no) AS n
                   FROM table_cells c JOIN document_tables d ON d.id = c.table_id
                   WHERE d.document_id = %(id)s AND c.row_no >= d.header_rows GROUP BY c.table_id) c ON c.table_id = t.id
        WHERE t.document_id = %(id)s ORDER BY t.page_no, r.seq
        """, {"id": document_id}).fetchall()
    return [_item((r["title"] or "").replace(" | ", ", ").strip(" :") or "Untitled table",
                  _count(r["n"], "row") + (f", continues from page {r['continues']}" if r["continues"] else ""), r) for r in rows]


def _charts(conn: Connection, document_id: UUID) -> list[dict]:
    rows = conn.execute("SELECT text, page_no, bbox FROM regions WHERE document_id = %s AND type = 'figure' AND method = 'vision' ORDER BY page_no, seq",
                        (document_id,)).fetchall()
    items = []
    for r in rows:
        kind, title, how = _CHART.fullmatch(r["text"].split("\n", 1)[0].strip()).groups()
        items.append(_item(title or "Untitled chart", how or (kind or "Chart").lower(), r))
    return items


def _metrics(conn: Connection, document_id: UUID) -> list[dict]:
    """One item for each metric. It opens the newest year, from a main statement when there is one."""
    rows = conn.execute(
        """
        SELECT DISTINCT ON (f.metric_key) f.metric_key, r.page_no, c.bbox,
               array(SELECT DISTINCT y.fiscal_year FROM facts y WHERE y.document_id = f.document_id
                     AND y.metric_key = f.metric_key AND y.fiscal_year IS NOT NULL ORDER BY 1) AS years
        FROM facts f JOIN table_cells c ON c.id = f.cell_id JOIN regions r ON r.id = c.region_id
        WHERE f.document_id = %s AND f.metric_key IS NOT NULL
        ORDER BY f.metric_key, f.fiscal_year DESC NULLS LAST, f.is_primary DESC, f.period_type = 'year' DESC, r.page_no, f.id
        """, (document_id,)).fetchall()
    order = list(METRICS)
    rows = sorted((r for r in rows if r["metric_key"] in METRICS), key=lambda r: order.index(r["metric_key"]))
    return [_item(METRICS[r["metric_key"]][0], ", ".join(map(str, r["years"])) or "year not stated", r) for r in rows]


def _organisations(conn: Connection, document_id: UUID) -> list[dict]:
    """Names that end in a legal suffix. A company written without one is not listed."""
    rows = conn.execute("SELECT text, page_no, bbox FROM regions WHERE document_id = %s AND method <> 'link' ORDER BY page_no, seq", (document_id,)).fetchall()
    found: dict[str, dict] = {}
    for r in rows:
        for name in names(r["text"]):
            entry = found.setdefault(_key(name), {"first": r, "spellings": Counter(), "pages": set()})
            entry["spellings"][name] += 1
            entry["pages"].add(r["page_no"])
    _merge(found)
    best = sorted(found.values(), key=lambda e: -len(e["pages"]))[:MAX_ORGANISATIONS]
    return [_item(e["spellings"].most_common(1)[0][0], f"mentioned on {_count(len(e['pages']), 'page')}", e["first"]) for e in best]


def names(text: str) -> list[str]:
    result = []
    for m in _NAME.finditer(" ".join(text.split())):
        words = m[1].split()
        cut = max((i + 1 for i, w in enumerate(words) if w.lower() in _LEADING and words[i + 1:i + 2] != ["&"]), default=0)
        if m[1].startswith("Bank of "):
            cut = 0
        if words[cut:]:
            name = " ".join(words[cut:])
            result.append(name + m[0][len(m[1]):])
    return result


def _key(name: str) -> str:
    return " ".join(re.sub(r"[.,]", "", name).casefold().split())


def _merge(found: dict[str, dict]) -> None:
    """One name may end with another: "Officer Acme, Inc." or a name cut by a table column. The one on more pages is kept."""
    for long in sorted(found, key=len, reverse=True):
        words = long.split()
        for short in (" ".join(words[i:]) for i in range(1, len(words) - 1)):
            if short in found:
                keep, drop = (long, short) if len(found[long]["pages"]) >= len(found[short]["pages"]) else (short, long)
                other = found.pop(drop)
                found[keep]["pages"] |= other["pages"]
                found[keep]["first"] = min(found[keep]["first"], other["first"], key=lambda r: r["page_no"])
                break