"""Extraction on small PDFs drawn here, so the expected result is known exactly."""

import app  # noqa: F401
import pymupdf
import pytest
from app.ingest.extract import extract_page
from app.ingest.tables import is_value

LABEL, COLS = 60, (380, 470)


def draw(rows, y=100, columns=COLS, page=None, bold=()):
    """rows: (indent, label, values). Values are right-aligned, as in financial statements."""
    page = page or pymupdf.open().new_page()
    for n, (indent, label, values) in enumerate(rows):
        font = "hebo" if n in bold else "helv"
        page.insert_text((LABEL + indent, y), label, fontsize=9, fontname=font)
        for x, v in zip(columns, values):
            if v:
                shift = pymupdf.get_text_length(v.rstrip(")"), fontsize=9)
                page.insert_text((x - shift, y), v, fontsize=9)
        y += 14
    return page


STATEMENT = [
    (0, "", ["2022", "2021"]),
    (0, "Operating expenses:", []),
    (10, "Research and development", ["$26,251", "$21,914"]),
    (10, "Adjustment for net gains and losses that were realized and included in net", []),
    (20, "income", ["(334)", "258"]),
    (20, "Total operating expenses", ["51,345", "-"]),
]


def table_of(page):
    tables = [r.table for r in extract_page(page).regions if r.table]
    assert len(tables) == 1
    return tables[0]


def test_borderless_table():
    t = table_of(draw(STATEMENT))
    values = {(" ".join(c.row_path[-1].split()[:2]), c.column_path[-1]): c.text for c in t.cells if c.col and c.row >= t.header_rows}
    assert values == {
        ("Research and", "2022"): "$26,251", ("Research and", "2021"): "$21,914",
        ("Adjustment for", "2022"): "(334)", ("Adjustment for", "2021"): "258",
        ("Total operating", "2022"): "51,345", ("Total operating", "2021"): "-",
    }
    wrapped = next(c for c in t.cells if c.text == "(334)")
    assert wrapped.row_path[-1].endswith("included in net income")  # two printed lines, one label
    assert next(c for c in t.cells if c.text == "$26,251").row_path[0] == "Operating expenses:"


def test_cell_boxes_surround_the_printed_number():
    page = draw(STATEMENT)
    for c in table_of(page).cells:
        if c.col:
            assert c.text in page.get_text(clip=pymupdf.Rect(c.box) + (-1, -1, 1, 1))


def test_missing_value_does_not_shift_the_row():
    rows = [(0, "", ["2022", "2021"]), (0, "Alpha", ["1,000", "2,000"]), (0, "Beta", [None, "3,000"]), (0, "Gamma", ["4,000", "5,000"])]
    t = table_of(draw(rows))
    assert [c.column_path for c in t.cells if c.text == "3,000"] == [["2021"]]


def test_numbers_inside_prose_are_not_a_table():
    page = pymupdf.open().new_page()
    for i in range(6):
        page.insert_text((60, 100 + 13 * i), f"In 2022 we sold 1,{i}00 units for $4,{i}00 in total, and 2021 was similar.", fontsize=10)
    regions = extract_page(page).regions
    assert [r.type for r in regions] == ["text"]


def test_two_columns_are_read_one_after_the_other():
    page = pymupdf.open().new_page()
    for i in range(25):
        page.insert_text((50, 100 + 13 * i), f"left column line number {i} has words", fontsize=9)
        page.insert_text((330, 100 + 13 * i), f"right column line number {i} has words", fontsize=9)
    text = " ".join(r.text for r in extract_page(page).regions)
    assert text.index("left column line number 24") < text.index("right column line number 0")


def test_rotated_page_boxes_stay_on_the_page():
    page = draw(STATEMENT)
    page.set_rotation(90)
    c = extract_page(page)
    for r in c.regions:
        x, y, w, h = c.normalise(r.box)
        assert 0 <= x and 0 <= y and w > 0 and h > 0 and x + w <= 1.000001 and y + h <= 1.000001


def test_blank_page():
    c = extract_page(pymupdf.open().new_page())
    assert c.regions == [] and c.issues == []


@pytest.mark.parametrize("text, expected", [
    ("26,251", True), ("$(3)", True), ("— %", True), ("$—", True), ("11.3 years", True), ("NM", True),
    ("Item 7", False), ("Q4", False), ("", False), ("1,23", False), ("3-5", False),
])
def test_is_value(text, expected):
    assert is_value(text) is expected


def test_plain_caption_and_nil_values():
    page = pymupdf.open().new_page()
    page.insert_text((60, 86), "Attendance at committee meetings during the year", fontsize=9)
    t = table_of(draw([(0, "Director", ["2022", "2021"]), (0, "Mathur", ["1", "2"]), (0, "Mehrotra", ["Nil", "Nil"]), (0, "Khan", ["2", "2"])], page=page))
    assert t.title == "Attendance at committee meetings during the year"
    assert [c.text for c in t.cells if c.col == 0 and c.row >= t.header_rows] == ["Mathur", "Mehrotra", "Khan"]

def linked_page(uri="https://example.com/me/42", label="Portfolio"):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 100), f"Contact me here: {label} or by post at the usual address", fontsize=10)
        r = page.search_for(label)[0]
        page.insert_link({"kind": pymupdf.LINK_URI, "from": r, "uri": uri})
        page = pymupdf.open("pdf", pdf.tobytes())[0]  # a new link is only listed after saving
    assert len(page.get_links()) == 1
    return page, r


def test_address_behind_clickable_text_is_saved():
    page, r = linked_page()
    text, link = extract_page(page).regions
    assert (link.text, link.method) == ("Link: Portfolio: https://example.com/me/42", "link")
    assert abs(link.box[0] - r.x0) < 1 and abs(link.box[3] - r.y1) < 1  # the citation highlights the clickable words


@pytest.mark.parametrize("uri, label", [
    ("https://example.com/me", "https://example.com/me"),  # already printed
    ("javascript:alert(1)", "Portfolio"), ("file:///C:/secret.txt", "Portfolio"), ("mailto:a@example.com", "a@example.com"),
])
def test_links_that_are_not_saved(uri, label):
    assert [r.method for r in extract_page(linked_page(uri, label)[0]).regions] == ["text_layer"]