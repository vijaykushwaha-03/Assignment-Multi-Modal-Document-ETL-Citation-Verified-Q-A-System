"""Fault injection: failures, crashes and competing workers must not lose or repeat work."""

import threading
from collections import Counter

import pytest
from app import db as database
from app.ingest import embed, queue, worker as worker_module
from app.ingest.worker import PermanentError, Worker
from app.llm.limiter import RateLimited

from conftest import make_pdf


@pytest.fixture
def make_worker(client, db, monkeypatch):
    """Real worker, real database and real extraction. Only the embedding model is replaced."""
    monkeypatch.setattr(embed, "embed_passages", lambda texts: ["[" + ",".join(["0.1"] * 384) + "]" for _ in texts])
    state = client.app.state
    return lambda: Worker(state.pool, state.storage, None)


@pytest.fixture
def seen(monkeypatch):
    """Counts how often each page is extracted, and can make chosen pages fail."""
    calls, broken, real = Counter(), {}, worker_module.extract_page

    def extract(page, *readers):
        n = page.number + 1
        calls[n] += 1
        if n in broken:
            raise broken[n]
        return real(page, *readers)

    monkeypatch.setattr(worker_module, "extract_page", extract)
    calls.broken = broken
    return calls


def drain(w, limit=500):
    for _ in range(limit):
        if not w.run_once():
            return
    raise AssertionError("queue never became empty")


def skip_delays(db):
    db.execute("UPDATE page_tasks SET run_after = now()")


def test_only_the_failed_page_runs_again(upload, client, db, make_worker, seen):
    doc = upload(make_pdf(50, "Net sales on page")).json()["id"]
    seen.broken[37] = PermanentError("vision model timed out")
    w = make_worker()
    drain(w)
    body = client.get(f"/api/documents/{doc}").json()
    assert body["status"] == "failed" and body["pages"].count("done") == 49 and body["pages"][36] == "failed"
    assert body["issues"][0]["page"] == 37 and "vision model timed out" in body["issues"][0]["detail"]
    before = db.execute("SELECT id, page_no FROM regions ORDER BY id").fetchall()

    seen.broken.clear()
    assert client.post(f"/api/documents/{doc}/retry").status_code == 200
    drain(w)
    assert seen[37] == 2 and all(seen[n] == 1 for n in range(1, 51) if n != 37)
    after = db.execute("SELECT id, page_no FROM regions ORDER BY id").fetchall()
    assert [r for r in after if r[1] != 37] == before  # other pages untouched
    body = client.get(f"/api/documents/{doc}").json()
    assert body["status"] == "ready" and body["issues"] == []
    assert db.execute("SELECT count(*) FROM chunks WHERE embedding IS NULL").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM chunks c JOIN chunk_regions x ON x.chunk_id = c.id JOIN regions r ON r.id = x.region_id WHERE r.page_no = 37").fetchone()[0] > 0


def test_temporary_error_is_retried_then_reported(upload, client, db, make_worker, seen):
    doc = upload(make_pdf(1)).json()["id"]
    seen.broken[1] = RuntimeError("connection reset")
    w = make_worker()
    for attempt in range(1, queue.MAX_ATTEMPTS + 1):
        assert w.run_once()
        assert seen[1] == attempt
        if attempt < queue.MAX_ATTEMPTS:
            assert not w.run_once()  # it waits before the next attempt
        skip_delays(db)
    assert client.get(f"/api/documents/{doc}").json()["pages"] == ["failed"]


def test_rate_limit_waits_without_using_an_attempt(upload, db, make_worker, seen):
    upload(make_pdf(1))
    seen.broken[1] = RateLimited(30)
    w = make_worker()
    for _ in range(8):  # more than MAX_ATTEMPTS
        assert w.run_once()
        status, attempt, wait = db.execute("SELECT status, attempt, extract(epoch FROM run_after - now()) FROM page_tasks").fetchone()
        assert (status, attempt) == ("pending", 0) and 25 < wait <= 30
        skip_delays(db)


def test_crashed_worker_page_is_taken_over(upload, client, db, make_worker, seen):
    doc = upload(make_pdf(1)).json()["id"]
    pool = client.app.state.pool
    with pool.connection() as conn:
        dead = queue.claim(conn, "dead-worker")
    w = make_worker()
    assert not w.run_once()  # the lease still protects the page
    db.execute("UPDATE page_tasks SET lease_until = now() - interval '1 second'")
    drain(w)
    assert client.get(f"/api/documents/{doc}").json()["status"] == "ready"
    # The first worker wakes up late. Its result must be refused.
    with pytest.raises(queue.LostLease), pool.connection() as conn:
        queue.check_owner(conn, dead)
    assert db.execute("SELECT count(*), count(DISTINCT (page_no, seq)) FROM regions").fetchone() in [(1, 1)]


def test_two_workers_never_repeat_a_page_or_deadlock(upload, client, db, make_worker, seen):
    doc = upload(make_pdf(40, "Revenue")).json()["id"]
    errors = []
    w1, w2 = make_worker(), make_worker()
    for w in (w1, w2):
        real = w._usage
        w._usage = lambda task, started, outcome, real=real: (errors.append(task) if outcome != "ok" else None, real(task, started, outcome))
    threads = [threading.Thread(target=drain, args=(w,)) for w in (w1, w2)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    drain(w1)
    assert errors == []
    assert sorted(seen) == list(range(1, 41)) and set(seen.values()) == {1}
    assert client.get(f"/api/documents/{doc}").json()["status"] == "ready"
    assert db.execute("SELECT stage, count(*) FROM page_tasks WHERE page_no = 0 GROUP BY 1 ORDER BY 1").fetchall() == [("embed", 1), ("structure", 1)]


def test_embedding_resumes_after_a_failed_batch(upload, client, db, make_worker, monkeypatch):
    doc = upload(make_pdf(1)).json()["id"]
    w = make_worker()
    with client.app.state.pool.connection() as conn:
        conn.execute("UPDATE page_tasks SET status = 'done'")
        conn.execute("INSERT INTO chunks (document_id, seq, kind, text) SELECT %s, n, 'prose', 'text ' || n FROM generate_series(1, 80) n", (doc,))
        conn.execute("INSERT INTO page_tasks (document_id, page_no, stage) VALUES (%s, 0, 'embed')", (doc,))
    good, sizes = embed.embed_passages, []

    def flaky(texts):
        sizes.append(len(texts))
        if len(sizes) == 2:
            raise RuntimeError("out of memory")
        return good(texts)

    monkeypatch.setattr(embed, "embed_passages", flaky)
    w.run_once()
    skip_delays(db)
    drain(w)
    assert sizes == [32, 32, 32, 16]  # the first batch was not repeated


def test_equal_text_in_another_document_is_not_embedded_again(upload, client, db, make_worker, monkeypatch):
    import pymupdf

    def report(*texts):
        with pymupdf.open() as pdf:
            for t in texts:
                pdf.new_page().insert_text((72, 300), t)
            return pdf.tobytes()

    embedded, good = [], embed.embed_passages
    monkeypatch.setattr(embed, "embed_passages", lambda texts: (embedded.extend(texts), good(texts))[1])
    shared = "Shared paragraph " * 5
    # Long enough that each page becomes its own chunk.
    monkeypatch.setattr(worker_module.structure, "CHUNK_WORDS", 5)
    upload(report(shared, "Only in the first report"))
    drain(make_worker())
    second = upload(report(shared, "Only in the second report")).json()["id"]
    drain(make_worker())
    assert len(embedded) == 3 and "second" in embedded[-1]
    assert db.execute("SELECT count(*) FROM chunks WHERE embedding IS NULL").fetchone()[0] == 0
    # The reused vector still belongs to a chunk that cites the second document.
    rows = db.execute("SELECT DISTINCT r.document_id::text FROM chunks c JOIN chunk_regions x ON x.chunk_id = c.id JOIN regions r ON r.id = x.region_id WHERE c.document_id = %s", (second,)).fetchall()
    assert rows == [(second,)]


def test_document_stage_failure_is_visible_and_retryable(upload, client, db, make_worker, monkeypatch):
    doc = upload(make_pdf(1)).json()["id"]
    real = worker_module.structure.build
    monkeypatch.setattr(worker_module.structure, "build", lambda *_: (_ for _ in ()).throw(PermanentError("bad table")))
    w = make_worker()
    drain(w)
    body = client.get(f"/api/documents/{doc}").json()
    assert body["status"] == "failed" and body["issues"][0]["page"] == 0 and body["issues"][0]["retryable"]
    monkeypatch.setattr(worker_module.structure, "build", real)
    client.post(f"/api/documents/{doc}/retry")
    drain(w)
    assert client.get(f"/api/documents/{doc}").json()["status"] == "ready"


def test_retry_with_nothing_to_do(upload, client):
    doc = upload(make_pdf(1)).json()["id"]
    assert client.post(f"/api/documents/{doc}/retry").status_code == 409


def test_pool_setting(database_url):
    with database.create_pool(database_url, max_size=2) as pool, pool.connection() as conn:
        assert conn.execute("SELECT 1 AS one").fetchone() == {"one": 1}


# ------------------------------------------------ tables split across pages

def split_pdf(second_header=(), shift=0):
    """A table that runs to the bottom of page 1 and carries on at the top of page 2."""
    import pymupdf
    from test_extract import draw

    first = [(0, "", ["2022", "2021"])] + [(0, f"Item number {n}", [f"1,{n:03}", f"2,{n:03}"]) for n in range(20)]
    second = [*second_header, (0, "Research and development", ["5,005", "2,845"]), (0, "Other costs", ["1,111", "2,222"])]
    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((60, 480), "Operating costs (in millions)", fontsize=11, fontname="hebo")
    draw(first, y=496, page=page)
    draw(second, y=70, page=pdf.new_page(), columns=(380 + shift, 470 + shift))
    return pdf.tobytes()


def test_split_table_inherits_headings_and_cites_its_own_page(upload, client, db, make_worker):
    doc = upload(split_pdf()).json()["id"]
    drain(make_worker())
    rows = db.execute("SELECT f.fiscal_year, f.value, t.page_no FROM facts f JOIN table_cells c ON c.id = f.cell_id JOIN document_tables t ON t.id = c.table_id"
                      " WHERE f.metric_key = 'r_and_d' ORDER BY 1").fetchall()
    assert rows == [(2021, 2845 * 10**6, 2), (2022, 5005 * 10**6, 2)]  # year and unit come from page 1
    issues = client.get(f"/api/documents/{doc}").json()["issues"]
    assert [(i["page"], i["type"]) for i in issues] == [(2, "split_table")]


def test_neighbouring_table_with_its_own_headings_is_not_joined(upload, client, db, make_worker):
    upload(split_pdf(second_header=[(0, "", ["2020", "2019"])]))
    drain(make_worker())
    assert db.execute("SELECT count(*) FROM document_tables WHERE continues_id IS NOT NULL").fetchone()[0] == 0
    rows = db.execute("SELECT fiscal_year, unit, metric_key FROM facts WHERE metric_raw = 'Research and development' ORDER BY 1").fetchall()
    # Its own years are used. No currency is printed for this table, so it is not presented as company R&D.
    assert rows == [(2019, "number", None), (2020, "number", None)]


def test_uncertain_join_is_flagged_and_not_guessed(upload, client, db, make_worker):
    doc = upload(split_pdf(shift=-35)).json()["id"]
    drain(make_worker())
    assert db.execute("SELECT count(*) FROM facts WHERE metric_raw = 'Research and development'").fetchone()[0] == 0
    assert [(i["page"], i["type"]) for i in client.get(f"/api/documents/{doc}").json()["issues"]] == [(2, "uncertain_join")]

def test_finished_document_can_be_read_again(upload, client, db, make_worker, seen):
    doc = upload(make_pdf(3), "My Report.pdf").json()
    other = upload(make_pdf(2, "Other"), "second.pdf").json()
    assert queue.read_again(db, "report") == []  # still processing
    w = make_worker()
    drain(w)
    before = sum(seen.values())
    db.row_factory = database.dict_row
    assert queue.read_again(db, "my report") == ["My Report.pdf"]
    drain(w)
    assert sum(seen.values()) == before + 3
    assert {d["id"]: d["status"] for d in client.get("/api/documents").json()} == {doc["id"]: "ready", other["id"]: "ready"}

@pytest.mark.parametrize("breaks", [False, True])
def test_document_deleted_while_a_page_is_processed(upload, client, db, make_worker, monkeypatch, breaks):
    doc, other = upload(make_pdf(2)).json()["id"], upload(make_pdf(1, "Other")).json()["id"]
    db.execute("UPDATE page_tasks SET priority = 1 WHERE document_id = %s", (doc,))
    real = worker_module.extract_page

    def extract(page, *readers):
        monkeypatch.setattr(worker_module, "extract_page", real)
        assert client.delete(f"/api/documents/{doc}").status_code == 204
        if breaks:
            raise RuntimeError("the page failed as well")
        return real(page, *readers)

    monkeypatch.setattr(worker_module, "extract_page", extract)
    drain(make_worker())
    assert [(d["id"], d["status"]) for d in client.get("/api/documents").json()] == [(other, "ready")]
    assert db.execute("SELECT count(*) FROM regions WHERE document_id = %s", (doc,)).fetchone()[0] == 0