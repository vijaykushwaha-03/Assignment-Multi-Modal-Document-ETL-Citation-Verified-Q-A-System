"""The verifier, the calculations and the full question flow with a scripted model."""

import json
import re
from decimal import Decimal
from uuid import uuid4

import pytest
from app.ingest import embed
from app.qa.evidence import Evidence, Source, show_value
from app.qa.verify import Rejected, verify

APPLE, AMD, OTHER = uuid4(), uuid4(), uuid4()
COMPANIES = ["Apple Inc.", "Advanced Micro Devices, Inc."]


def source(doc=APPLE, region=1, label="R&D, 2022"):
    return Source(doc, 32, region, (0.1, 0.1, 0.2, 0.02), label)


def fact(id, value, year, doc=APPLE, company="Apple Inc."):
    return Evidence(id, "fact", company, f"{company} R&D {year}", doc, {year}, show_value(Decimal(value), "USD"), [source(doc, year)], Decimal(value))


PASSAGE = "Growth in R&D expense was driven primarily by increases in headcount. The Company has 164,000 employees."
PACK = {e.id: e for e in [
    fact("F1", 21914 * 10**6, 2021), fact("F2", 26251 * 10**6, 2022), fact("F3", 5005 * 10**6, 2022, AMD, COMPANIES[1]), fact("F9", 1, 2022, OTHER, "Else"),
    Evidence("D1", "derived", "Apple Inc.", "increase of 19.8% from 2021 (F1) to 2022 (F2)", APPLE, {2021, 2022}, "19.8%", [source()], Decimal("19.8"), parents=("F1", "F2")),
    Evidence("P1", "passage", "Apple Inc.", "Form 10-K 2022\n" + PASSAGE, APPLE, regions=[(PASSAGE, source(region=7))], sources=[source(region=7)]),
    Evidence("P2", "passage", "Apple Inc.", "Form 10-K 2021\nOther text entirely.", APPLE, regions=[("Other text entirely.", source(region=8))], sources=[source(region=8)]),
    Evidence("T1", "table", "Apple Inc.", "Table 2022\nMathur | 1\nKhan | 2", APPLE, {2022}, cells=[("1", "Mathur", source(region=9, label="Mathur")), ("2", "Khan", source(region=9))], sources=[source(region=9)]),
]}


def check(text, ids, quote=""):
    return verify(text, ids, quote, PACK, COMPANIES, {APPLE, AMD})


def test_placeholders_are_filled_by_code():
    v = check("Apple R&D rose from {F1} in 2021 to {F2} in 2022, up {D1}.", ["{F1}", "[F2]", "D1"])
    assert v.text == "Apple R&D rose from $21,914 million in 2021 to $26,251 million in 2022, up 19.8%."
    assert {s.region_id for s in v.sources} >= {2021, 2022}


@pytest.mark.parametrize("text, ids, quote, reason", [
    ("Apple R&D was $26,300 million in 2022.", ["F2"], "", "number that is not in"),
    ("Apple R&D was {F2} in 2023.", ["F2"], "", "mentions 2023"),
    ("Apple R&D was {F7}.", ["F7"], "", "does not exist"),
    ("Apple R&D was high.", [], "", "no evidence"),
    ("Apple R&D was {F9}.", ["F9"], "", "not selected"),
    ("Advanced Micro Devices spent {F2} in 2022.", ["F2"], "", "names Advanced Micro Devices"),
    ("Apple R&D fell by {D1} in 2022.", ["D1"], "", "wrong direction"),
    ("Apple R&D grew because of headcount.", ["P1"], "", "no supporting quote"),
    ("Apple R&D grew because of AI.", ["P1"], "driven primarily by artificial intelligence", "quotes text that is not"),
    ("Apple has 200,000 employees.", ["P1"], "The Company has 164,000 employees", "number that is not in"),
    ("Mathur attended 5 meetings.", ["T1"], "", "number that is not in"),
])
def test_wrong_claims_are_rejected(text, ids, quote, reason):
    with pytest.raises(Rejected, match=reason):
        check(text, ids, quote)


def test_quote_decides_which_passage_is_cited():
    v = check("Apple said headcount drove R&D growth.", ["P2", "P1"], "driven primarily by increases in headcount")
    assert [s.region_id for s in v.sources] == [7]
    with pytest.raises(Rejected, match="2021"):  # only the 2022 report contains the quote
        check("In 2021 and 2022 headcount drove R&D growth.", ["P2", "P1"], "driven primarily by increases in headcount")


def test_number_from_a_table_cites_its_cell():
    assert check("Mathur attended 1 meeting.", ["T1"]).sources[0].label == "Mathur"


def test_common_lowercase_word_matching_company_prefix_is_allowed():
    text = "The company invests in advanced packaging technologies."
    pack = {"P1": Evidence("P1", "passage", "Apple Inc.", text, APPLE, regions=[(text, source(region=4))], sources=[source(region=4)])}
    v = verify(text, ["P1"], "advanced packaging technologies", pack, COMPANIES, {APPLE, AMD})
    assert "advanced packaging" in v.text


def test_quote_may_start_with_the_heading_above_the_passage():
    text = "Python, Django, XGBoost • Built three classifiers."
    pack = {"P1": Evidence("P1", "passage", "cv.pdf", f"Page 2 of the file | Asha > LedgerCast - Risk Forecasting\n{text}", APPLE, regions=[(text, source(region=3))], sources=[source(region=3)])}
    claim = lambda quote: verify("LedgerCast was built with Django.", ["P1"], quote, pack, COMPANIES, {APPLE})
    assert claim("LedgerCast - Risk Forecasting Python, Django, XGBoost").sources[0].region_id == 3
    for wrong in ("LedgerCast - Risk Forecasting", "LedgerCast - Risk Forecasting Java, Spring", "Page 2 of the file Asha"):
        with pytest.raises(Rejected, match="quotes text"):
            claim(wrong)


LINKS = "Link: Portfolio: https://example.com/me-1/"
LINK_PACK = {"P1": Evidence("P1", "passage", "Apple Inc.", LINKS, APPLE, regions=[("Contact: Portfolio", source(region=1)), (LINKS, source(region=2))], sources=[source(region=1)])}


def test_web_address_is_cited_at_its_own_link():
    v = verify("The portfolio is at https://example.com/me-1/.", ["P1"], LINKS, LINK_PACK, COMPANIES, {APPLE})
    assert v.sources[0].region_id == 2 and "https://example.com/me-1/" in v.text


@pytest.mark.parametrize("url", ["https://example.com/me-2/", "https://example.org/me-1/", "https://example.com/me-1/x"])
def test_changed_web_address_is_rejected(url):
    with pytest.raises(Rejected, match="web address"):
        verify(f"The portfolio is at {url}.", ["P1"], LINKS, LINK_PACK, COMPANIES, {APPLE})


@pytest.mark.parametrize("value, unit, shown", [
    (26251 * 10**6, "USD", "$26,251 million"), (-2722 * 10**6, "USD", "-$2,722 million"), ("6.11", "USD/share", "$6.11"), ("-0.27", "USD/share", "-$0.27"),
    ("43.3", "percent", "43.3%"), (16325819 * 1000, "shares", "16,325.8 million shares"), (550, "USD", "$550"), (100, "number", "100"),
])
def test_display(value, unit, shown):
    assert show_value(Decimal(value), unit) == shown


# ------------------------------------------------ whole flow, scripted model

class ScriptedLLM:
    def __init__(self, replies):
        self.replies, self.prompts = replies, []

    def complete(self, reply, system, user, *, stage, **_):
        self.prompts.append((stage, user))
        return reply.model_validate(self.replies[stage].pop(0))


@pytest.fixture
def report(upload, db, monkeypatch):
    """One finished document with R&D for 2021 and 2022 and one paragraph."""
    from conftest import make_pdf

    doc = upload(make_pdf(2)).json()["id"]
    vector = "[" + ",".join(["0.1"] * 384) + "]"
    monkeypatch.setattr(embed, "embed_query", lambda _: vector)
    db.execute("UPDATE page_tasks SET status = 'done'")
    db.execute("UPDATE documents SET company = 'Apple Inc.', title = 'Form 10-K 2022', fiscal_year = 2022")
    add = lambda seq, kind, text: db.execute(
        "INSERT INTO regions (document_id, page_no, type, seq, bbox, text, method) VALUES (%s, 2, %s, %s, '{0.1,0.1,0.5,0.1}', %s, 'text_layer') RETURNING id", (doc, kind, seq, text)).fetchone()[0]
    table = db.execute("INSERT INTO document_tables (document_id, region_id, page_no, title) VALUES (%s, %s, 2, 'Consolidated statements of operations') RETURNING id", (doc, add(1, "table", ""))).fetchone()[0]
    for col, (year, value) in enumerate([(2022, 26251), (2021, 21914)], 1):
        cell = db.execute("INSERT INTO table_cells (table_id, region_id, row_no, col_no, raw_text, bbox) SELECT id, region_id, 1, %s, %s, '{0.5,0.1,0.1,0.02}' FROM document_tables WHERE id = %s RETURNING id",
                          (col, f"{value:,}", table)).fetchone()[0]
        db.execute("INSERT INTO facts (document_id, cell_id, company, metric_raw, metric_key, period_label, fiscal_year, value, unit, row_path, is_primary)"
                   " VALUES (%s, %s, 'Apple Inc.', 'Research and development', 'r_and_d', %s, %s, %s, 'USD', '{Research and development}', true)", (doc, cell, str(year), year, value * 10**6))
    chunk = db.execute("INSERT INTO chunks (document_id, seq, kind, text, embedding) VALUES (%s, 1, 'prose', %s, %s::vector) RETURNING id", (doc, PASSAGE, vector)).fetchone()[0]
    db.execute("INSERT INTO chunk_regions VALUES (%s, %s)", (chunk, add(2, "text", PASSAGE)))
    return doc


def plan(**kw):
    return dict(intent="quantitative", documents=["D1"], metrics=[dict(key="r_and_d", label="Research and development")], years=[2021, 2022], period="year",
                calculation="change", companies_not_uploaded=[], search_text="research and development") | kw


def run(client, doc, replies, question="How did R&D change?"):
    llm = client.app.state.llm = ScriptedLLM(replies)
    r = client.post("/api/ask", json={"question": question, "document_ids": [doc]})
    assert r.status_code == 200
    return [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")], llm


def draft(*claims, answerable=True, missing=""):
    return dict(answerable=answerable, missing=missing, claims=[dict(text=t, evidence=e, quote=q) for t, e, q in claims])


def test_verified_answer_is_streamed_and_saved(client, db, report):
    events, llm = run(client, report, {
        "plan": [plan()], "support": [dict(results=[dict(claim=1, supported=True)])],
        "answer": [draft(("Apple R&D rose from {F1} in 2021 to {F2} in 2022, up {D1}.", ["F1", "F2", "D1"], ""), ("Apple R&D was $1 in 2022.", ["F2"], ""))]})
    claims = [e["claim"] for e in events if e["type"] == "claim"]
    assert [c["text"] for c in claims] == ["Apple R&D rose from $21,914 million in 2021 to $26,251 million in 2022, up 19.8%."]
    assert claims[0]["citations"][0] == {"docId": report, "page": 2, "regionId": claims[0]["citations"][0]["regionId"], "box": [0.5, 0.1, 0.1, 0.02], "label": "Research and development, 2021"}
    assert "1 rejected" in events[-1]["summary"]
    assert db.execute("SELECT accepted, count(*) FROM claims GROUP BY 1 ORDER BY 1").fetchall() == [(False, 1), (True, 1)]
    assert db.execute("SELECT outcome FROM queries").fetchone() == ("answered",)


def test_missing_year_is_refused_without_asking_for_an_answer(client, db, report):
    events, llm = run(client, report, {"plan": [plan(years=[2025])]}, "What was R&D in 2025?")
    assert [s for s, _ in llm.prompts] == ["plan"]  # no evidence, so the model is never asked
    refusal = next(e for e in events if e["type"] == "refusal")
    assert "No 2025 figure" in refusal["text"] and not any(e["type"] == "claim" for e in events)
    assert db.execute("SELECT outcome FROM queries").fetchone() == ("refused",)


def test_partial_answer_names_the_gap(client, report):
    events, _ = run(client, report, {"plan": [plan(years=[2022, 2025])], "answer": [draft(("Apple R&D was {F1} in 2022.", ["F1"], ""))],
                                     "support": [dict(results=[dict(claim=1, supported=True)])]})
    assert [e["type"] for e in events if e["type"] in ("claim", "missing")] == ["claim", "missing"]


def test_a_gap_does_not_hide_the_figure_that_was_found(client, report):
    events, llm = run(client, report, {"plan": [plan(years=[2022, 2016])], "support": [dict(results=[dict(claim=1, supported=True)])],
                                       "answer": [draft(answerable=False, missing="2016"), draft(("Apple R&D was {F1} in 2022.", ["F1"], ""))]})
    assert [e["type"] for e in events if e["type"] in ("claim", "missing", "refusal")] == ["claim", "missing"]


def test_question_while_the_page_is_being_processed_again(client, db, report):
    db.execute("DELETE FROM regions WHERE type = 'text'")  # what a page retry does first
    events, _ = run(client, report, {"plan": [plan(intent="narrative", metrics=[], years=[])]})
    assert [e["type"] for e in events if e["type"] in ("claim", "error", "refusal")] == ["refusal"]


def test_company_that_is_not_uploaded(client, report):
    events, _ = run(client, report, {"plan": [plan(documents=[], companies_not_uploaded=["Microsoft"])]})
    assert "Microsoft is not in the selected documents" in next(e for e in events if e["type"] == "refusal")["text"]


def test_unsupported_claims_are_retried_once_then_refused(client, report):
    bad = draft(("Apple R&D grew because of AI.", ["P1"], "driven primarily by increases in headcount"))
    no = dict(results=[dict(claim=1, supported=False)])
    events, llm = run(client, report, {"plan": [plan(intent="narrative", metrics=[], years=[])], "answer": [bad, bad], "support": [no, no]})
    assert [s for s, _ in llm.prompts] == ["plan", "answer", "support", "answer", "support"]
    assert "rejected" in llm.prompts[3][1]
    assert any(e["type"] == "refusal" for e in events) and not any(e["type"] == "claim" for e in events)


def test_claim_without_a_verdict_is_not_shown(client, report):
    ok = draft(("Apple R&D was {F1} in 2021.", ["F1"], ""))
    events, _ = run(client, report, {"plan": [plan()], "answer": [ok, ok], "support": [dict(results=[]), dict(results=[])]})
    assert not any(e["type"] == "claim" for e in events)


def test_question_limits(client, report):
    assert client.post("/api/ask", json={"question": "x" * 1001, "document_ids": [report]}).status_code == 422
    assert client.post("/api/ask", json={"question": "What is this?", "document_ids": []}).status_code == 422


def test_passages_are_never_dropped_for_low_similarity(client, report, monkeypatch):
    """"Work experience" scores low against "Professional experience", but the passage has the answer."""
    monkeypatch.setattr(embed, "embed_query", lambda _: "[" + ",".join(["-0.1"] * 384) + "]")  # the opposite direction
    events, llm = run(client, report, {
        "plan": [plan(intent="narrative", metrics=[], years=[], calculation="none", search_text="zebra")], "support": [dict(results=[dict(claim=1, supported=True)])],
        "answer": [draft(("Apple gives this reason.", ["P1"], PASSAGE[:80]))]})
    assert [e["claim"]["text"] for e in events if e["type"] == "claim"] == ["Apple gives this reason."]


def test_short_document_is_read_whole_and_in_order(client, db, report):
    from app.qa.planner import Plan, scope
    from app.qa.retrieve import SHORT_DOCUMENT, collect

    def add(first, last, text):
        for seq in range(first, last):
            chunk = db.execute("INSERT INTO chunks (document_id, seq, kind, text) VALUES (%s, %s, 'prose', %s) RETURNING id", (report, seq, f"part {seq} {text}")).fetchone()[0]
            db.execute("INSERT INTO chunk_regions SELECT %s, id FROM regions WHERE type = 'text' LIMIT 1", (chunk,))

    def parts():
        with client.app.state.pool.connection() as conn:
            pack = collect(conn, Plan(**plan(intent="narrative", metrics=[], years=[], search_text="part")), scope(conn, [report]))
        return [int(m[1]) for e in pack.items if (m := re.search(r"part (\d+)", e.text))]

    add(2, 16, "x")
    assert parts() == list(range(2, 16))
    add(16, 17, "y" * SHORT_DOCUMENT)
    assert len(parts()) <= 8  # a long document is searched


@pytest.mark.parametrize("text, warned", [("Chart: Net sales (line chart, values are estimated from the axis)\nSales: 2021: 410", True), ("Diagram: Supply chain\nParts go to the factory first.", False)])
def test_only_claims_from_a_chart_say_that_values_are_approximate(client, db, report, text, warned):
    db.execute("DELETE FROM chunks")
    for seq, (kind, region, body) in enumerate([("prose", "text", PASSAGE), ("chart", "figure", text)], 5):
        r = db.execute("INSERT INTO regions (document_id, page_no, type, seq, bbox, text, method) VALUES (%s, 2, %s, %s, '{0.1,0.1,0.5,0.1}', %s, 'vision') RETURNING id", (report, region, seq, body)).fetchone()[0]
        c = db.execute("INSERT INTO chunks (document_id, seq, kind, text) VALUES (%s, %s, %s, %s) RETURNING id", (report, seq, kind, body)).fetchone()[0]
        db.execute("INSERT INTO chunk_regions VALUES (%s, %s)", (c, r))
    for issue in ("chart_read", "chart_unread"):
        db.execute("INSERT INTO extraction_issues (document_id, page_no, severity, type, title, detail, retryable) VALUES (%s, 2, 'warning', %s, 'x', '', false)", (report, issue))
    events, _ = run(client, report, {
        "plan": [plan(intent="narrative", metrics=[], years=[], calculation="none")], "support": [dict(results=[dict(claim=1, supported=True), dict(claim=2, supported=True)])],
        "answer": [draft(("Apple gives this reason.", ["P1"], PASSAGE[:80]), ("Apple shows this in a picture.", ["P2"], text.split("\n")[1]))]})
    prose, picture = [e["claim"].get("warning", "") for e in events if e["type"] == "claim"]
    assert prose == "" and ("approximate" in picture) is warned
