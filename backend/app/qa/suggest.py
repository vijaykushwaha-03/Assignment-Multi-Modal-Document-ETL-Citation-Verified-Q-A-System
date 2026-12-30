"""Example questions for the selected documents, built from what was extracted. No model is called."""

import re
from collections import defaultdict
from itertools import zip_longest
from uuid import UUID

from psycopg import Connection

LIMIT = 8
# Metrics worth asking about, the most useful first.
PHRASES = {"revenue": "revenue", "r_and_d": "R&D spending", "net_income": "net income", "operating_income": "operating income",
           "total_assets": "total assets", "eps_diluted": "diluted EPS"}
# A heading that matches gives the question. {of} becomes " in NAME" when several documents are selected.
TOPICS = [
    (r"certifications?\b.*|licen[cs]es and certifications", "Which certifications are listed{of}?"),
    (r"(professional |work )?experience|employment history", "What work experience is described{of}?"),
    (r"((technical|key|core) )?skills", "Which technical skills are listed{of}?"),
    (r"((key|selected|personal) )?projects", "Which projects are described{of}?"),
    (r"education", "What education is listed{of}?"),
]
COMPANY_TOPICS = [
    (r".*\bsupply\b.*", "What supply chain risks does {name} describe?"),
    (r"competition", "What does {name} say about competition?"),
    (r".*\bcybersecurity\b.*", "What cybersecurity risks does {name} describe?"),
    (r"human capital.*", "What does {name} say about its employees?"),
]


def suggest(conn: Connection, document_ids: list[UUID]) -> list[str]:
    docs = conn.execute("SELECT id, filename, company FROM documents WHERE id = ANY(%s) ORDER BY created_at DESC, id", (document_ids,)).fetchall()
    groups: dict[str, list[UUID]] = defaultdict(list)  # reports of one company belong together
    for d in docs:
        groups[_short(d["company"]) if d["company"] else _readable(d["filename"])].append(d["id"])
    known = {_short(d["company"]) for d in docs if d["company"]}
    figures = {name: _figures(conn, groups[name]) for name in groups if name in known}
    alone = len(groups) == 1

    own = []
    for i, (name, ids) in enumerate(groups.items()):
        questions = _figure_questions(name, figures.get(name, {}))
        topics = _topic_questions(conn, ids, name, name in known, "" if alone else f" in {name}")
        questions = [q for pair in zip_longest(questions, topics) for q in pair if q] or [f"What is {'this document' if alone else name} about?"]
        shift = 0 if alone else i % 2 % len(questions)  # neighbours show different kinds of question
        own.append(questions[shift:] + questions[:shift])
    result = _comparisons(figures) + [q for row in zip_longest(*own) for q in row if q]
    return list(dict.fromkeys(result))[:LIMIT]


def _short(company: str) -> str:
    return re.sub(r",?\s+(inc|incorporated|corp|corporation|ltd|limited|llc|plc)\.?$", "", company.strip(), flags=re.I)


def _readable(filename: str) -> str:
    return re.sub(r"[_\s]+", " ", re.sub(r"\.pdf$", "", filename, flags=re.I)).strip()


def _figures(conn: Connection, ids: list[UUID]) -> dict[str, set[int]]:
    found: dict[str, set[int]] = defaultdict(set)
    for r in conn.execute("SELECT DISTINCT metric_key, fiscal_year FROM facts WHERE document_id = ANY(%s) AND is_primary AND period_type = 'year'"
                          " AND fiscal_year IS NOT NULL AND metric_key = ANY(%s)", (ids, list(PHRASES))).fetchall():
        found[r["metric_key"]].add(r["fiscal_year"])
    return found


def _figure_questions(name: str, figures: dict[str, set[int]]) -> list[str]:
    questions = []
    for i, key in enumerate(k for k in PHRASES if k in figures):
        year = max(figures[key])
        owner = f"{name}'" if name.endswith("s") else f"{name}'s"
        if i % 2 and year - 1 in figures[key]:
            questions.append(f"How did {owner} {PHRASES[key]} change from {year - 1} to {year}?")
        else:
            questions.append(f"What {'were' if PHRASES[key].endswith('s') else 'was'} {owner} {PHRASES[key]} in {year}?")
    return questions


def _comparisons(figures: dict[str, dict[str, set[int]]]) -> list[str]:
    """Only for a year that at least two of the companies report."""
    questions = []
    for key, phrase in PHRASES.items():
        years = defaultdict(list)
        for name, own in figures.items():
            for year in own.get(key, ()):
                years[year].append(name)
        year = max(years, key=lambda y: (len(years[y]), y), default=None)
        if year is None or len(years[year]) < 2:
            continue
        both = [n for n in years[year] if n in years.get(year - 1, [])]
        if questions and 2 <= len(both) <= 4:
            return [*questions, f"Compare {phrase} in {year - 1} and {year} for {', '.join(both[:-1])} and {both[-1]}"]
        if not questions:
            questions.append(f"Which company had the highest {phrase} in {year}?")
    return questions


def _topic_questions(conn: Connection, ids: list[UUID], name: str, company: bool, of: str) -> list[str]:
    headings = [" ".join(r["text"].split()) for r in conn.execute(
        "SELECT text FROM regions WHERE document_id = ANY(%s) AND type = 'heading' AND length(text) < 120 ORDER BY document_id, page_no, seq", (ids,)).fetchall()]
    questions = [q.format(of=of, name=name) for pattern, q in (COMPANY_TOPICS if company else TOPICS) if any(re.fullmatch(pattern, h.strip(" :."), re.I) for h in headings)]
    if company:
        return questions
    link = conn.execute("SELECT 1 FROM regions WHERE document_id = ANY(%s) AND method = 'link' AND text ILIKE 'Link: Portfolio:%%' LIMIT 1", (ids,)).fetchone()
    if link:
        questions.insert(1, f"What is the portfolio link{of}?")
    if not questions:  # any other document: ask about its own longer sections
        rows = conn.execute("SELECT section_path[array_upper(section_path, 1)] AS h FROM chunks WHERE document_id = ANY(%s) AND length(text) > 200 ORDER BY id", (ids,)).fetchall()
        names = dict.fromkeys(" ".join(r["h"].split()) for r in rows if r["h"])
        questions = [f"What is said about “{h}”{of}?" for h in names if re.fullmatch(r"[A-Z][A-Za-z&,’' -]{9,49}", h) and 2 <= len(h.split()) <= 7][:4]
    return questions