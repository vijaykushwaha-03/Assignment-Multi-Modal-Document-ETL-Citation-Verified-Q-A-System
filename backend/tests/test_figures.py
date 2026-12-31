"""Charts on small PDFs drawn here: found, read or reported, searchable, and never a fact."""

import json

import app  # noqa: F401
import httpx
import pymupdf
import pytest
from app.ingest import embed, figures
from app.ingest.extract import extract_page
from app.ingest.figures import Figure
from app.ingest.worker import Worker
from app.llm.client import LLMError
from app.llm.limiter import RateLimited

from test_pipeline import drain
from test_providers import ok

BLUE, GREY = (0.2, 0.4, 0.8), (0.9, 0.9, 0.9)


def blank():
    return pymupdf.open().new_page()


def lines(points=5, page=None):
    page = page or blank()
    s = page.new_shape()
    s.draw_polyline([(100 + 300 * i / (points - 1), 300 - 37 * i % 90) for i in range(points)])
    s.finish(color=BLUE, closePath=False)
    s.commit()
    page.draw_line((100, 320), (400, 320))
    page.draw_line((100, 180), (100, 320))
    return page


def bars(axis=True, sideways=False):
    page = blank()
    for i, size in enumerate((120, 180, 260, 180)):
        at = 200 + 40 * i
        page.draw_rect((100, at, 100 + size, at + 25) if sideways else (at, 400 - size, at + 25, 400), fill=BLUE, color=None)
    if axis:
        page.draw_line(*(((100, 190), (100, 360)) if sideways else ((190, 400), (360, 400))))
    return page


def pie():
    page = blank()
    s, start = page.new_shape(), pymupdf.Point(250, 150)
    for angle in (120, 90, 100, 50):
        start = s.draw_sector((250, 250), start, angle)
        s.finish(fill=BLUE, color=(1, 1, 1))
    s.commit()
    return page


def picture(width, height, page=None):
    page = page or blank()
    pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 40, 40))
    pix.set_rect(pix.irect, (200, 80, 40))
    page.insert_image((100, 100, 100 + width, 100 + height), pixmap=pix, keep_proportion=False)
    return page


def boxes(*, fill, radius=None):
    page = blank()
    for i in range(3):
        page.draw_rect((80 + 8 * i, 100 + 8 * i, 480 - 8 * i, 300 - 8 * i), fill=fill, color=BLUE, radius=radius)
    return page


def table(shaded=True):
    page = blank()
    for i, label in enumerate(["", "Net sales", "Cost of sales", "Gross margin", "Research", "Marketing", "Other"]):
        y = 100 + 14 * i
        if i % 2 and shaded:
            page.draw_rect((60, y - 10, 480, y + 4), fill=GREY, color=None)
        for x, text in ((62, label), (380, f"{i},{i}00" if i else "2022"), (450, f"{i},{i}50" if i else "2021")):
            page.insert_text((x, y), text, fontsize=9)
    return page


def find(page):
    return figures.find(page, [pymupdf.Rect(i["bbox"]) * page.rotation_matrix for i in page.get_image_info()])


@pytest.mark.parametrize("page", [lines(), lines(12), pie(), bars(), bars(sideways=True), bars(axis=False), bars(axis=False, sideways=True), picture(200, 150)],
                         ids=["line of 5 years", "long line", "pie", "bars", "sideways bars", "bars without an axis", "sideways without an axis", "picture"])
def test_charts_and_pictures_are_found(page):
    assert len(find(page)) == 1


@pytest.mark.parametrize("page", [blank(), table(), boxes(fill=(1, 1, 1)), boxes(fill=GREY), boxes(fill=GREY, radius=0.1), picture(60, 60)],
                         ids=["blank", "shaded table", "white boxes", "grey boxes", "round corners", "logo"])
def test_other_drawings_are_not_charts(page):
    assert find(page) == []


@pytest.mark.parametrize("turn", [90, 180, 270])
def test_chart_on_a_turned_page(turn):
    page = lines()
    page.set_rotation(turn)
    box, = find(page)
    assert box in page.rect and abs(box) == pytest.approx(300 * 140, rel=0.02)
    pix = pymupdf.Pixmap(figures.picture(page, box))
    assert not pix.is_unicolor


def test_area_of_a_table_that_was_read_is_skipped():
    page = bars()
    box, = find(page)
    assert figures.find(page, [], [tuple(box)]) == []
    x = (box.x0 + box.x1) / 2
    assert figures.find(page, [], [(box.x0, box.y0, x, box.y1), (x, box.y0, box.x1, box.y1)]) == []  # two tables side by side


def test_only_the_largest_pictures_are_read():
    page = blank()
    for i in range(5):
        page.insert_image((50, 20 + 150 * i, 200 + 20 * i, 140 + 150 * i), pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 40, 40)), keep_proportion=False)
    assert [round(b.x1) for b in find(page)] == [240, 260, 280]


# ------------------------------------------------ what a page keeps

def figure(**kw):
    return Figure(**dict(kind="chart", title="Net sales", form="line chart", axes="year; USD millions", values_printed=False, summary="Sales rose.",
                         series=[dict(name="Sales", points=[dict(label="2021", value="about 410"), dict(label="2022", value="about 480")])]) | kw)


@pytest.mark.parametrize("read, issue, starts", [
    (None, "chart_unread", ""), (figure(), "chart_read", "Chart: Net sales (line chart, values are estimated from the axis)\n"),
    (figure(values_printed=True), None, "Chart: Net sales (line chart, values are printed on the chart)\n"),
    (figure(kind="diagram", series=[]), None, "Diagram: Net sales\nSales rose."),
    (figure(kind="other", title="", form="", axes="", summary="", series=[]), None, ""),
])
def test_every_picture_is_read_or_reported(read, issue, starts):
    content = extract_page(lines(), None, lambda png: read)
    region, = content.regions
    assert region.type == "figure" and region.text.startswith(starts) and bool(region.text) == bool(starts)
    assert [i.type for i in content.issues] == ([issue] if issue else [])
    assert not content.issues or content.issues[0].retryable == (issue == "chart_unread")


# ------------------------------------------------ the worker

@pytest.fixture
def process(client, db, make_llm, upload, monkeypatch):
    """Processes one page with a chart and one sentence, with the given answer from the AI service."""
    monkeypatch.setattr(embed, "embed_passages", lambda texts: ["[" + ",".join(["0.1"] * 384) + "]" for _ in texts])

    def run(handler):
        page = lines()
        page.insert_text((100, 500), "The company sells phones in many countries.")
        doc = upload(page.parent.tobytes()).json()["id"]
        drain(Worker(client.app.state.pool, client.app.state.storage, make_llm(handler)))
        return client.get(f"/api/documents/{doc}").json()
    return run


def test_chart_that_was_read_becomes_a_chunk_and_no_fact(process, db):
    body = process(lambda _: ok(figure().model_dump_json()))
    assert body["status"] == "warnings" and [i["type"] for i in body["issues"]] == ["chart_read"] and body["facts"] == 0
    assert db.execute("SELECT kind, text LIKE 'Chart: Net sales%%about 480%%' FROM chunks ORDER BY seq").fetchall() == [("prose", False), ("chart", True)]


@pytest.mark.parametrize("reply", [
    httpx.Response(429, headers={"retry-after": "20700"}, text="insufficient_quota"), httpx.Response(500), httpx.Response(401), ok("no JSON")])
def test_page_is_finished_when_the_chart_cannot_be_read(process, db, reply):
    body = process(lambda _: reply)
    assert body["pages"] == ["warning"] and [(i["type"], i["retryable"]) for i in body["issues"]] == [("chart_unread", True)]
    assert db.execute("SELECT kind FROM chunks").fetchall() == [("prose",)]


@pytest.mark.parametrize("asked, waits", [(80, 80), (3600, 900)])
def test_short_limit_postpones_the_page(process, db, asked, waits):
    body = process(lambda _: httpx.Response(429, headers={"retry-after": str(asked)}))
    assert body["status"] == "processing" and body["issues"] == []
    attempt, left = db.execute("SELECT attempt, extract(epoch FROM run_after - now())::float8 FROM page_tasks").fetchone()
    assert attempt == 0 and waits - 10 < left <= waits


def test_reading_errors_do_not_leave_the_worker(client):
    class Broken:
        def __init__(self, error):
            self.error = error

        def complete(self, *_, **__):
            raise self.error

    task = type("Task", (), dict(document_id=None, page_no=1))
    look = lambda error: Worker(client.app.state.pool, client.app.state.storage, Broken(error))._read_figure(task, b"")
    assert look(LLMError("down")) is None and look(RateLimited(900, True)) is None
    with pytest.raises(RateLimited):
        look(RateLimited(5))


def test_request_carries_the_picture(process):
    seen = []
    process(lambda r: seen.append(json.loads(r.content)) or ok(figure().model_dump_json()))
    assert [p["type"] for p in seen[0]["messages"][1]["content"]] == ["text", "image_url"]


def test_axis_label_is_not_used_as_title():
    assert figures.as_text(figure(title="2017"), "Five-year return").startswith("Chart: Five-year return")
    assert figures.as_text(figure(title="2017"), "2018").startswith("Chart: without a title")
