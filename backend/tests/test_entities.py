"""What the library lists as extracted, and the place each item opens."""

from uuid import uuid4

import pytest

from app.entities import names
from conftest import make_pdf

BOX = [0.1, 0.2, 0.3, 0.05]


@pytest.fixture
def doc(client, upload):
    return upload(make_pdf(3)).json()["id"]


@pytest.fixture
def region(db, doc):
    seq = iter(range(100))

    def add(page, type="text", text="", method="text_layer", box=BOX):
        return db.execute("INSERT INTO regions (document_id, page_no, type, seq, bbox, text, method) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                          (doc, page, type, next(seq), box, text, method)).fetchone()[0]
    return add


@pytest.fixture
def table(db, doc, region):
    def add(page, title, rows, continues=None):
        """Rows are (metric_key, fiscal_year, is_primary, box). Returns the table id."""
        r = region(page, "table")
        t = db.execute("INSERT INTO document_tables (document_id, region_id, page_no, title, header_rows, columns, continues_id)"
                       " VALUES (%s, %s, %s, %s, 1, '{0,1}', %s) RETURNING id", (doc, r, page, title, continues)).fetchone()[0]
        for n, (metric, year, primary, box) in enumerate([(None, None, False, BOX), *rows]):
            c = db.execute("INSERT INTO table_cells (table_id, region_id, row_no, col_no, raw_text, bbox) VALUES (%s, %s, %s, 1, '5', %s) RETURNING id",
                           (t, r, n, box)).fetchone()[0]
            if metric:
                db.execute("INSERT INTO facts (document_id, cell_id, company, metric_raw, metric_key, period_label, fiscal_year, value, unit, is_primary)"
                           " VALUES (%s, %s, 'A', %s, %s, %s, %s, 5, 'USD', %s)", (doc, c, metric, metric, str(year), year, primary))
        return t
    return add


@pytest.fixture
def get(client, doc):
    return lambda: client.get(f"/api/documents/{doc}/entities").json()


def test_tables_in_page_order(table, get):
    first = table(2, "Debt", [(None, None, False, BOX)] * 2)
    table(3, None, [(None, None, False, BOX)], continues=first)
    table(1, "Net sales | By region:", [])
    assert [(t["name"], t["detail"], t["page"]) for t in get()["tables"]] == [
        ("Net sales, By region", "0 rows", 1), ("Debt", "2 rows", 2), ("Untitled table", "1 row, continues from page 2", 3)]
    assert get()["tables"][0]["box"] == BOX


def test_metric_opens_newest_year_in_a_main_statement(table, get):
    best = [0.5, 0.5, 0.1, 0.1]
    table(1, "Selected data", [("revenue", 2022, False, BOX), ("revenue", 2020, True, BOX), ("net_income", 2021, True, BOX)])
    table(2, "Income statement", [("revenue", 2022, True, best), ("revenue", 2021, True, BOX)])
    revenue, income = get()["metrics"]
    assert revenue == {"name": "Revenue", "detail": "2020, 2021, 2022", "page": 2, "box": best}
    assert (income["name"], income["detail"], income["page"]) == ("Net income", "2021", 1)


def test_charts_read_by_ai_only(region, get):
    region(1, "figure", "Chart: Sales (net) by year (bar chart, values are printed on the chart)\nAxes: year", "vision")
    region(2, "figure", "Diagram: How it works\nBoxes.", "vision")
    region(3, "figure", "a caption")
    assert [(c["name"], c["detail"], c["page"]) for c in get()["charts"]] == [
        ("Sales (net) by year", "bar chart, values are printed on the chart", 1), ("How it works", "diagram", 2)]


def test_organisations_are_counted_once_per_page(region, get):
    region(1, text="Chief Executive Officer Acme Tools, Inc.")
    region(2, text="We sued Beta LLC. Acme Tools, Inc. and ACME Tools Inc. won.")
    region(3, text="In 2022 Acme Tools, Inc. grew.")
    assert [(o["name"], o["detail"], o["page"]) for o in get()["organisations"]] == [
        ("Acme Tools, Inc.", "mentioned on 3 pages", 1), ("Beta LLC", "mentioned on 1 page", 2)]


@pytest.mark.parametrize("text, expected", [
    ("a trust with The Bank of New York Mellon Trust Company, N.A., as trustee", ["Bank of New York Mellon Trust Company, N.A."]),
    ("On May 5, Samsung Electronics Co., Ltd. and S&P Dow Jones Indices LLC", ["Samsung Electronics Co., Ltd.", "S&P Dow Jones Indices LLC"]),
    ("Acme Trading (Shanghai) Co., Ltd. | China", ["Acme Trading (Shanghai) Co., Ltd."]),
    ("AMD GmbH, 1Life Healthcare, Inc. and iRobot Corporation", ["AMD GmbH", "1Life Healthcare, Inc.", "iRobot Corporation"]),
    ("the Corporation has Limited liability under the California General Corporation Law", []),
    ("We Include The Company. Agenda for Aging Limitedly", []),
])
def test_names(text, expected):
    assert names(text) == expected


def test_empty_and_missing_documents(client, get):
    assert get() == {"tables": [], "charts": [], "metrics": [], "organisations": []}
    assert client.get(f"/api/documents/{uuid4()}/entities").status_code == 404


def test_ai_calls_exclude_local_and_cached_steps(client, db, doc):
    for provider, outcome in [("local", "error"), ("ai", "ok"), ("ai", "cached"), ("ai", "timeout"), ("ai", "rate_limited")]:
        db.execute("INSERT INTO usage_events (document_id, stage, provider, latency_ms, outcome) VALUES (%s, 'x', %s, 1, %s)", (doc, provider, outcome))
    body = client.get(f"/api/documents/{doc}").json()
    assert (body["ai_calls"], body["ai_errors"]) == (3, 2)