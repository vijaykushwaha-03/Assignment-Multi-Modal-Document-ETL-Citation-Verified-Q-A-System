"""Values of research tables, and the warning for tables that were not recognised."""

import app  # noqa: F401
import pymupdf
import pytest
from app.ingest.extract import extract_page
from app.ingest.tables import Row, Segment, Word, is_value, looks_missed


@pytest.mark.parametrize("text, expected", [
    ("1.2 ± 0.3", True), ("12 (34.5%)", True), ("0.98 (0.87-1.10)", True), ("0.31–2.27", True), ("<0.001", True), ("1.2 ± 0.3*", True),
    ("3-5", False), ("2021 (52 weeks)", False), ("Group 1", False), ("February 9, 2023", False),
])
def test_values_in_research_tables(text, expected):
    assert is_value(text) is expected


def grid(rows, columns=(50, 200, 300, 400)):
    return [Row([Segment([Word(t, x, 20 * k, x + 40, 20 * k + 10)]) for t, x in zip(row, columns)]) for k, row in enumerate(rows)]


def test_unrecognised_table_is_noticed():
    rows = grid([["Office", "30", "67", "America"]] * 4)
    assert looks_missed(rows, [], scanned=False)
    assert not looks_missed(rows, [(0, 3, None)], scanned=False)  # it was saved as a table
    assert not looks_missed(rows[:3], [], scanned=False)
    assert looks_missed(rows[:2], [], scanned=True)  # rows are lost more easily on a scan


def test_signature_list_is_not_a_missed_table():
    assert not looks_missed(grid([["/s/ A. Person", "Director", "February 9, 2023"]] * 6), [], scanned=False)


def test_table_with_compound_values_is_saved():
    page = pymupdf.open().new_page()
    for k, row in enumerate([("Variable", "Treated", "Control"), ("Age", "54.1 (8.2)", "55.0 (7.9)"), ("Weight", "71.3 (9.0)", "70.2 (8.8)"),
                             ("Height", "1.71 (0.1)", "1.69 (0.1)"), ("Pulse", "72.4 (6.1)", "73.9 (6.6)")]):
        for text, x in zip(row, (72, 250, 400)):
            page.insert_text((x, 100 + 18 * k), text, fontsize=10)
    [table] = [r.table for r in extract_page(page).regions if r.table]
    cell = next(c for c in table.cells if c.text == "70.2 (8.8)")
    assert cell.row_path == ["Weight"] and cell.column_path == ["Control"]

def test_numbers_along_a_chart_axis_are_not_a_table():
    page = pymupdf.open().new_page()
    shape = page.new_shape()
    shape.draw_polyline([(150, 300), (220, 200), (290, 260), (360, 150), (430, 220)])
    shape.finish(closePath=False)
    shape.commit()
    for k in range(6):
        page.insert_text((100, 150 + 30 * k), f"${350 - 50 * k}", fontsize=9)
        page.insert_text((440, 150 + 30 * k), f"{60 - 10 * k}%", fontsize=9)
    regions = extract_page(page).regions
    assert "figure" in {r.type for r in regions} and "table" not in {r.type for r in regions}
    assert "$350" in " ".join(r.text for r in regions)


def test_page_picture_behind_hidden_text_is_not_a_figure():
    page = pymupdf.open().new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 40, 40))
    pix.set_rect(pix.irect, (240, 240, 240))
    page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
    for k in range(10):
        page.insert_text((72, 100 + 20 * k), "A line of the scanned letter that was made searchable.")
    content = extract_page(page)
    assert not content.issues and all(r.type != "figure" for r in content.regions)