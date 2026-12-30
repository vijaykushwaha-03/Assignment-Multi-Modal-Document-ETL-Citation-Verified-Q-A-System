"""Suggested questions must come from the selected documents."""

import pytest

from conftest import make_pdf


@pytest.fixture
def add(client, db, upload):
    def document(name, company=None, headings=(), figures=(), link=None):
        doc = upload(make_pdf(1, name), name + ".pdf").json()["id"]
        db.execute("UPDATE documents SET company = %s WHERE id = %s", (company, doc))
        region = "INSERT INTO regions (document_id, page_no, type, seq, bbox, text, method) VALUES (%s, 1, %s, %s, '{0.1,0.1,0.1,0.1}', %s, %s) RETURNING id"
        for i, h in enumerate(headings):
            db.execute(region, (doc, "heading", i, h, "text_layer"))
        if link:
            db.execute(region, (doc, "text", 50, link, "link"))
        for i, (metric, year) in enumerate(figures):
            r = db.execute(region, (doc, "table", 100 + i, "", "text_layer")).fetchone()[0]
            t = db.execute("INSERT INTO document_tables (document_id, region_id, page_no, header_rows, columns) VALUES (%s, %s, 1, 1, '{0,1}') RETURNING id", (doc, r)).fetchone()[0]
            c = db.execute("INSERT INTO table_cells (table_id, region_id, row_no, col_no, raw_text, bbox) VALUES (%s, %s, 1, 1, '5', '{0.1,0.1,0.1,0.1}') RETURNING id", (t, r)).fetchone()[0]
            db.execute("INSERT INTO facts (document_id, cell_id, company, metric_raw, metric_key, period_label, fiscal_year, value, unit, is_primary)"
                       " VALUES (%s, %s, %s, %s, %s, %s, %s, 5, 'USD', true)", (doc, c, company, metric, metric, str(year), year))
        return doc
    return document


@pytest.fixture
def ideas(client):
    return lambda *docs: client.get("/api/suggestions", params={"doc": docs}).json()


def test_resume_gets_no_finance_questions(add, ideas):
    resume = add("My_Resume", headings=["CERTIFICATIONS AND BADGES", "EDUCATION"], link="Link: Portfolio: https://example.com/")
    assert ideas(resume) == ["Which certifications are listed?", "What is the portfolio link?", "What education is listed?"]


def test_one_report(add, ideas):
    report = add("r", "Apple Inc.", ["Competition", "Certifications"], [("revenue", 2022), ("total_assets", 2022), ("net_income", 2022), ("net_income", 2021)])
    assert ideas(report) == ["What was Apple's revenue in 2022?", "What does Apple say about competition?",
                             "How did Apple's net income change from 2021 to 2022?", "What were Apple's total assets in 2022?"]


def test_companies_are_compared_only_on_shared_years(add, ideas):
    a = add("a", "Apple Inc.", figures=[("revenue", 2022), ("r_and_d", 2022), ("r_and_d", 2021)])
    b = add("b", "QUALCOMM Incorporated", figures=[("revenue", 2022), ("r_and_d", 2022), ("r_and_d", 2021)])
    old = add("c", "Amazon.com, Inc.", figures=[("revenue", 1997)])
    resume = add("My_Resume", headings=["Skills"])
    both = ideas(a, b, resume)
    assert both[0] == "Which company had the highest revenue in 2022?"
    assert both[1] in ("Compare R&D spending in 2021 and 2022 for Apple and QUALCOMM", "Compare R&D spending in 2021 and 2022 for QUALCOMM and Apple")
    assert "Which technical skills are listed in My Resume?" in both
    assert not [q for q in ideas(a, old) if "Which company" in q or "Compare" in q]
    assert not [q for q in ideas(a) if "QUALCOMM" in q]


def test_nothing_known_or_nothing_selected(add, ideas):
    assert ideas(add("plain")) == ["What is this document about?"]
    assert ideas() == []