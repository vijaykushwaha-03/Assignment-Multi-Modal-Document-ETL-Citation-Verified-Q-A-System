"""Collect evidence: exact facts through SQL, and passages through vector plus keyword search."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from psycopg import Connection

from ..ingest import embed
from ..ingest.metrics import METRICS
from .evidence import Evidence, Source, round_to, show_value
from .planner import DocInfo, Plan

RRF_K = 60
SHORT_DOCUMENT = 6000  # characters. A resume or letter is read whole, because a search could miss a part


@dataclass
class Pack:
    items: list[Evidence] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unresolved: bool = False  # a figure was not found by name, but may still be in a table or passage

    def add(self, prefix: str, **kw) -> Evidence:
        n = sum(e.id.startswith(prefix) for e in self.items) + 1
        item = Evidence(id=f"{prefix}{n}", **kw)
        self.items.append(item)
        return item


_FACT = """
SELECT f.id, f.document_id, f.company, f.metric_raw, f.metric_key, f.period_label, f.period_end, f.fiscal_year, f.value, f.unit,
       f.row_path, f.column_path, f.is_primary, t.title, c.raw_text, c.bbox, c.region_id, t.page_no
FROM facts f JOIN table_cells c ON c.id = f.cell_id JOIN document_tables t ON t.id = c.table_id
WHERE f.document_id = ANY(%(docs)s) AND f.period_type = %(period)s
  AND (%(years)s::int[] = '{}' OR f.fiscal_year = ANY(%(years)s))
"""


def collect(conn: Connection, plan: Plan, docs: list[DocInfo]) -> Pack:
    pack = Pack()
    chosen = [d for d in docs if d.alias in plan.documents]
    if plan.metrics and chosen:
        _facts(conn, plan, chosen, pack)
        _calculate(plan, pack)
    if chosen and (plan.intent != "quantitative" or pack.unresolved):
        _passages(conn, plan, chosen, pack)
    return pack


# ---------------------------------------------------------------- figures

def _facts(conn, plan: Plan, docs: list[DocInfo], pack: Pack) -> None:
    by_company: dict[str, list[DocInfo]] = defaultdict(list)
    for d in docs:
        by_company[d.company].append(d)
    years = plan.years
    ends: dict[str, set] = defaultdict(set)
    for company, group in by_company.items():
        order = {d.id: (d.fiscal_year or 0) for d in group}
        for metric in plan.metrics:
            rows = []
            if metric.key:
                rows = conn.execute(_FACT + " AND f.metric_key = %(key)s", dict(docs=list(order), period=plan.period, years=years, key=metric.key)).fetchall()
            found = _best_per_year(rows, order, pack, company)
            wanted = years or ([max(found)] if found else [None])
            for year in wanted:
                if year in found:
                    _add_fact(pack, found[year], ends)
                    continue
                if metric.key and _known_elsewhere(conn, list(order), metric.key, plan.period):
                    # The report prints this figure for other years, so this year is truly absent.
                    name = METRICS[metric.key][0].lower()
                    pack.missing.append(f"No {year or ''} figure for {name} was found for {company}.".replace("  ", " "))
                    continue
                similar = _by_label(conn, list(order), metric.label, year, plan.period)
                for row in similar:
                    _add_fact(pack, row, ends)
                pack.unresolved = True
    months = {c: max(e).strftime("%B") for c, e in ends.items() if e}
    if len(set(months.values())) > 1:
        pack.notes.append("Fiscal years end in different months: " + "; ".join(f"{c} in {m}" for c, m in months.items()) + ".")


def _best_per_year(rows: list[dict], order: dict, pack: Pack, company: str) -> dict[int, dict]:
    """One row per year: main statements first, then the newest report, then the value printed most often."""
    grouped: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        grouped[r["fiscal_year"]].append(r)
    best = {}
    for year, options in grouped.items():
        times = Counter(r["value"] for r in options)
        options.sort(key=lambda r: (not r["is_primary"], -order[r["document_id"]], -times[r["value"]], r["page_no"], r["id"]))
        best[year] = options[0]
        restated = {r["value"] for r in options if r["is_primary"] and r["document_id"] != options[0]["document_id"]} - {options[0]["value"]}
        if options[0]["is_primary"] and restated:
            old = ", ".join(show_value(v, options[0]["unit"]) for v in sorted(restated))
            pack.notes.append(f"{company} reports a different {year} figure for “{options[0]['metric_raw']}” in another uploaded report ({old}). The newest report is used.")
    return best


def _known_elsewhere(conn, docs, key, period) -> bool:
    return conn.execute("SELECT 1 FROM facts WHERE document_id = ANY(%s) AND metric_key = %s AND period_type = %s LIMIT 1", (docs, key, period)).fetchone() is not None


def _by_label(conn, docs, label: str, year: int | None, period: str) -> list[dict]:
    """Rows whose own label shares words with the one asked for. Each keeps its full path, so the model can tell them apart."""
    rows = conn.execute(
        _FACT.replace("SELECT f.id", "SELECT ts_rank(to_tsvector('english', array_to_string(f.row_path, ' ') || ' ' || coalesce(t.title, '') || ' ' || array_to_string(f.column_path, ' ')), q.q) AS score, f.id")
        .replace("WHERE", "CROSS JOIN (SELECT replace(plainto_tsquery('english', %(label)s)::text, '&', '|')::tsquery AS q) q WHERE", 1)
        + " AND (to_tsvector('english', f.metric_raw) @@ q.q OR to_tsvector('english', array_to_string(f.column_path, ' ')) @@ q.q)"
          " ORDER BY score DESC, f.is_primary DESC, f.fiscal_year DESC, length(f.metric_raw), t.page_no, f.id LIMIT 8",
        dict(docs=docs, period=period, years=[year] if year else [], label=label)).fetchall()
    return rows


def _add_fact(pack: Pack, r: dict, ends: dict) -> Evidence | None:
    source = Source(r["document_id"], r["page_no"], r["region_id"], tuple(r["bbox"]), f"{r['metric_raw'][:60]}, {r['fiscal_year']}")
    if any(source in e.sources for e in pack.items):
        return None
    if r["period_end"]:
        ends[r["company"]].add(r["period_end"])
    where = " > ".join([*( [r["title"][:120]] if r["title"] else []), *r["row_path"]])
    heading = " / ".join(h for h in r["column_path"])
    display = show_value(r["value"], r["unit"])
    return pack.add("F", kind="fact", company=r["company"], document_id=r["document_id"], years={r["fiscal_year"]}, value=r["value"], display=display,
                    text=f"{r['company']} | {where} | column: {heading or r['period_label']} | fiscal {r['fiscal_year']} | {display}", sources=[source],
                    metric_key=r["metric_key"])


def _calculate(plan: Plan, pack: Pack) -> None:
    """All arithmetic happens here, in decimal, never in the model."""
    facts = [e for e in pack.items if e.kind == "fact"]
    if pack.unresolved:
        return  # more than one candidate row, so it is not clear what to calculate with
    series: dict[tuple, list[Evidence]] = defaultdict(list)
    for e in facts:
        series[e.company, e.sources[0].label.rsplit(",", 1)[0]].append(e)

    def derive(text, display, value, parents):
        pack.add("D", kind="derived", company=parents[0].company, document_id=parents[0].document_id, text=text, display=display, value=value,
                 years=set().union(*(p.years for p in parents)), sources=[s for p in parents for s in p.sources], parents=tuple(p.id for p in parents))

    if plan.calculation in ("change", "rank") or len(plan.years) > 1:
        for (company, label), items in series.items():
            items.sort(key=lambda e: min(e.years))
            for a, b in zip(items, items[1:]):
                if not a.value or a.value < 0:
                    continue
                percent = round_to((b.value - a.value) / a.value * 100, 1)
                word = "increase" if percent > 0 else "decrease" if percent < 0 else "no change"
                derive(f"{company} | {label} | {word} of {abs(percent)}% from {min(a.years)} ({a.id}) to {min(b.years)} ({b.id})", f"{abs(percent)}%", percent, (a, b))
    if plan.calculation == "ratio" and len(plan.metrics) == 2 and all(m.key for m in plan.metrics):
        by_key: dict[tuple, dict[str, Evidence]] = defaultdict(dict)
        wanted_keys = {m.key for m in plan.metrics}
        for e in facts:
            key = e.metric_key or plan.metrics[_metric_index(plan, e)].key
            if key in wanted_keys:
                by_key[e.company, min(e.years)][key] = e
        for (company, year), pair in by_key.items():
            if len(pair) == 2:
                top, bottom = pair[plan.metrics[0].key], pair[plan.metrics[1].key]
                if bottom.value:
                    ratio = round_to(top.value / bottom.value * 100, 1)
                    derive(f"{company} | {top.id} as a share of {bottom.id}, fiscal {year}: {ratio}%", f"{ratio}%", ratio, (top, bottom))
    if plan.calculation == "rank":
        ratios = [e for e in pack.items if e.kind == "derived" and "as a share of" in e.text]
        for year in sorted({y for e in facts for y in e.years}):
            row = [e for e in (ratios or facts) if e.years == {year}]
            if len({e.company for e in row}) > 1 and (ratios or len(plan.metrics) == 1):
                row.sort(key=lambda e: -e.value)
                pack.notes.append(f"RANK {year}, highest first: " + ", ".join(f"{e.company} ({e.id})" for e in row))


def _metric_index(plan: Plan, e: Evidence) -> int:
    from ..ingest.metrics import metric_key

    label = e.sources[0].label.rsplit(",", 1)[0]
    return 0 if metric_key([label], METRICS[plan.metrics[0].key][1]) == plan.metrics[0].key else 1


# ---------------------------------------------------------------- text and tables

def _passages(conn, plan: Plan, docs: list[DocInfo], pack: Pack) -> None:
    """Search each document separately, so one long report cannot take every place.

    There is no minimum similarity. Measured scores do not separate questions a document answers
    from ones it does not, so the model decides, and its claims are checked.
    """
    vector = embed.embed_query(plan.search_text)
    per_doc = max(2, min(8, 14 // len(docs)))
    if pack.unresolved and plan.intent == "quantitative":
        per_doc = max(2, min(4, 10 // len(docs)))
    conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
    found = []
    for d in docs:
        if len(docs) <= 3:
            whole = conn.execute("SELECT id, kind, section_path, text, sum(length(text)) OVER () AS size FROM chunks WHERE document_id = %s ORDER BY seq", (d.id,)).fetchall()
            if whole and whole[0]["size"] <= SHORT_DOCUMENT:
                found += [(d, r) for r in whole]
                continue
        rows = conn.execute(
            """
            WITH q AS (SELECT %(v)s::vector AS v, replace(plainto_tsquery('english', %(text)s)::text, '&', '|')::tsquery AS t),
            near AS (SELECT id, row_number() OVER (ORDER BY distance) AS r FROM (
                         SELECT id, embedding <=> %(v)s::vector AS distance FROM chunks
                         WHERE document_id = %(doc)s AND embedding IS NOT NULL ORDER BY embedding <=> %(v)s::vector LIMIT 24) x),
            words AS (SELECT id, row_number() OVER (ORDER BY rank DESC, id) AS r FROM (
                         SELECT c.id, ts_rank_cd(c.search, q.t, 1) AS rank FROM chunks c, q
                         WHERE c.document_id = %(doc)s AND c.search @@ q.t ORDER BY rank DESC, c.id LIMIT 24) x)
            SELECT c.id, c.kind, c.section_path, c.text,
                   COALESCE(1.0 / (%(k)s + near.r), 0) + COALESCE(1.0 / (%(k)s + words.r), 0) AS score
            FROM near FULL JOIN words USING (id) JOIN chunks c USING (id) ORDER BY score DESC, c.id LIMIT %(n)s
            """, dict(v=vector, text=plan.search_text, doc=d.id, k=RRF_K, n=per_doc)).fetchall()
        found += [(d, r) for r in rows]
    for d, r in found:
        regions = conn.execute(
            "SELECT g.id, g.page_no, g.bbox, g.text, g.type FROM chunk_regions cr JOIN regions g ON g.id = cr.region_id WHERE cr.chunk_id = %s ORDER BY g.page_no, g.seq",
            (r["id"],)).fetchall()
        if not regions:
            continue  # this page is being processed again, so there is nothing to cite yet
        section = " > ".join(r["section_path"])
        name = (r["section_path"][-1] if r["section_path"] else "Text")[:60]
        head = f"{d.company}, {d.title} | page {regions[0]['page_no']} | {section}"
        if not d.known:
            # A file of loose scans can hold pages from several companies, so show whose page this is.
            top = conn.execute("SELECT text FROM regions WHERE document_id = %s AND page_no = %s AND type IN ('text', 'heading') ORDER BY seq LIMIT 2",
                               (d.id, regions[0]["page_no"])).fetchall()
            head = f"Page {regions[0]['page_no']} of the file “{d.title}”, which begins: “{' / '.join(t['text'] for t in top)[:200]}” | {section}"
        if r["kind"] == "table_summary":
            _add_table(conn, pack, d, regions[0], head)
        else:
            sources = [(g["text"], Source(d.id, g["page_no"], g["id"], tuple(g["bbox"]), name)) for g in regions]
            pack.add("P", kind="passage", company=d.company, document_id=d.id, text=f"{head}\n{r['text']}", regions=sources, sources=[s for _, s in sources][:1])


def _add_table(conn, pack: Pack, d: DocInfo, region: dict, head: str) -> None:
    cells = conn.execute(
        "SELECT c.row_no, c.col_no, c.raw_text, c.bbox, c.row_path, t.title, t.unit_note FROM table_cells c JOIN document_tables t ON t.id = c.table_id"
        " WHERE t.region_id = %s ORDER BY c.row_no, c.col_no", (region["id"],)).fetchall()
    if not cells:
        return
    lines: dict[int, list[str]] = defaultdict(list)
    for c in cells:
        lines[c["row_no"]].append(c["raw_text"])
    title = cells[0]["title"] or ""
    body = "\n".join(" | ".join(v) for v in list(lines.values())[:45])
    located = [(c["raw_text"], " ".join(c["row_path"]), Source(d.id, region["page_no"], region["id"], tuple(c["bbox"]), (c["row_path"] or [title or "Table"])[-1][:60])) for c in cells]
    pack.add("T", kind="table", company=d.company, document_id=d.id, text=f"{head}\nTable: {title} {cells[0]['unit_note'] or ''}\n{body}", cells=located,
             sources=[Source(d.id, region["page_no"], region["id"], tuple(region["bbox"]), (title or "Table")[:60])],
             years={int(y) for y in re.findall(r"\b(?:19|20)\d{2}\b", body + title)})


__all__ = ["Pack", "collect", "Decimal"]
