import re
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pymupdf
import pytest

from conftest import make_pdf


def count(db, table):
    return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_upload_creates_one_task_per_page(upload, db):
    r = upload(make_pdf(50))
    assert r.status_code == 201
    body = r.json()
    assert body["page_count"] == 50 and body["pages"] == ["pending"] * 50 and body["status"] == "processing"
    rows = db.execute("SELECT page_no, stage, status FROM page_tasks ORDER BY page_no").fetchall()
    assert rows == [(n, "extract", "pending") for n in range(1, 51)]


def test_repeat_upload_returns_existing_document(upload, db):
    data = make_pdf(3)
    first, second = upload(data), upload(data, "renamed.pdf")
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]
    assert count(db, "page_tasks") == 3


def resaved(data: bytes, **options) -> bytes:
    """The same pages in a file with different bytes."""
    with pymupdf.open(stream=data) as pdf:
        pdf.set_metadata({"title": "a copy"})
        return pdf.tobytes(**options)


@pytest.mark.parametrize("options", [{}, {"garbage": 4, "deflate": True}])
def test_same_content_in_another_file_is_not_processed_again(upload, db, client, options):
    data = make_pdf(3)
    copy = resaved(data, **options)
    assert copy != data
    first, second = upload(data), upload(copy, "copy.pdf")
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["id"] == first.json()["id"]
    assert (first.json()["duplicate"], second.json()["duplicate"], upload(data).json()["duplicate"]) == (None, "content", "file")
    assert (count(db, "documents"), count(db, "page_tasks")) == (1, 3)
    kept = db.execute("SELECT sha256 FROM documents").fetchone()[0]
    assert client.app.state.storage.pdf_path(kept).exists()
    import hashlib
    assert not client.app.state.storage.pdf_path(hashlib.sha256(copy).hexdigest()).exists()


def test_simultaneous_copies_create_one_document(upload, db):
    data = make_pdf(4)
    files = [resaved(data, garbage=n) for n in range(4)] + [data]
    with ThreadPoolExecutor(5) as pool:
        codes = [r.status_code for r in pool.map(upload, files)]
    assert sorted(codes) == [200] * 4 + [201]
    assert (count(db, "documents"), count(db, "page_tasks")) == (1, 4)


def test_one_changed_digit_is_a_new_document_with_a_note(upload, db):
    def report(value):
        with pymupdf.open(stream=make_pdf(3)) as pdf:
            pdf[1].insert_text((100, 100), value, fontsize=7)
            return pdf.tobytes()

    first, second = upload(report("6.85"), "report.pdf"), upload(report("6.86"), "amended.pdf")
    assert (first.status_code, second.status_code) == (201, 201)
    assert (second.json()["similar_pages"], second.json()["similar_to"]) == (2, "report.pdf")
    assert first.json()["similar_to"] is None


def test_pages_with_equal_text_but_another_picture_differ(upload):
    def chart(top):
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((72, 72), "Revenue by year")
            page.draw_rect((100, top, 110, 200), fill=(0, 0.4, 0.7))
            return pdf.tobytes()

    assert [upload(chart(100)).status_code, upload(chart(99)).status_code] == [201, 201]


def test_same_page_with_another_link_is_a_new_document(upload):
    def page(uri):
        with pymupdf.open() as pdf:
            p = pdf.new_page()
            p.insert_text((72, 72), "Portfolio")
            p.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(70, 60, 120, 75), "uri": uri})
            return pdf.tobytes()

    first, copy, other = page("https://example.com/a"), resaved(page("https://example.com/a")), page("https://example.com/b")
    assert [upload(x).status_code for x in (first, copy, other)] == [201, 200, 201]


def test_older_documents_get_a_fingerprint(upload, db, client):
    from app import documents

    data = make_pdf(2)
    upload(data)
    before = db.execute("SELECT content_hash FROM documents").fetchone()
    db.execute("UPDATE documents SET content_hash = NULL")
    db.execute("UPDATE pages SET content_hash = NULL")
    documents.fill_fingerprints(client.app.state.pool, client.app.state.storage)
    assert db.execute("SELECT content_hash FROM documents").fetchone() == before
    assert upload(resaved(data)).json()["duplicate"] == "content"


def test_simultaneous_uploads_create_one_document(upload, db):
    data = make_pdf(4)
    with ThreadPoolExecutor(6) as pool:
        codes = [r.status_code for r in pool.map(lambda _: upload(data), range(6))]
    assert sorted(codes) == [200] * 5 + [201]
    assert (count(db, "documents"), count(db, "page_tasks")) == (1, 4)


@pytest.mark.parametrize("make, status, message", [
    (lambda: b"hello", 415, "not a PDF"),
    (lambda: b"", 422, "empty"),
    (lambda: b"%PDF-1.7 rubbish", 422, "damaged|no readable"),
    (lambda: make_pdf(1, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y"), 422, "password"),
    (lambda: make_pdf(61), 422, "61 pages"),
    (lambda: b"%PDF-1.7" + b"0" * (1 << 20), 413, "larger than 1 MB"),
])
def test_bad_files_are_rejected_and_leave_nothing_behind(upload, db, client, make, status, message):
    before = set(client.app.state.storage.root.rglob("*"))
    r = upload(make())
    assert r.status_code == status
    assert re.search(message, r.json()["detail"])
    assert count(db, "documents") == 0
    assert set(client.app.state.storage.root.rglob("*")) == before


def test_filename_is_reduced_to_a_name(upload):
    assert upload(make_pdf(1), "..\\..\\evil/../x.pdf").json()["filename"] == "x.pdf"


def test_page_image(upload, client):
    doc = upload(make_pdf(2)).json()
    url = f"/api/documents/{doc['id']}/pages/2/image"
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: client.get(url), range(4)))
    for r in responses:
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert r.content.startswith(b"\x89PNG") and r.content == responses[0].content
    assert client.get(f"/api/documents/{doc['id']}/pages/3/image").status_code == 404
    assert client.get(f"/api/documents/{doc['id']}/pages/0/image").status_code == 422


def test_unknown_document(client, db):
    assert client.get(f"/api/documents/{uuid4()}").status_code == 404
    assert client.get("/api/documents/not-an-id").status_code == 422
    assert client.get("/api/documents").json() == []


def test_status_is_derived_from_tasks_and_issues(upload, client, db):
    doc = upload(make_pdf(5)).json()["id"]
    db.execute("UPDATE page_tasks SET status = 'done' WHERE page_no IN (1, 2)")
    db.execute("UPDATE page_tasks SET status = 'failed' WHERE page_no = 3")
    db.execute("UPDATE page_tasks SET status = 'running', worker_id = 'w', lease_until = now() + interval '1 min' WHERE page_no = 4")
    db.execute("UPDATE page_tasks SET status = 'running', worker_id = 'w', lease_until = now() - interval '1 min' WHERE page_no = 5")
    db.execute("INSERT INTO extraction_issues (document_id, page_no, severity, type, title) VALUES (%s, 2, 'warning', 'low_ocr', 'Hard to read')", (doc,))
    get = lambda: client.get(f"/api/documents/{doc}").json()
    body = get()
    assert body["pages"] == ["done", "warning", "failed", "running", "pending"]
    assert body["status"] == "processing" and body["issues"][0]["page"] == 2
    db.execute("UPDATE page_tasks SET status = 'done' WHERE page_no > 3")
    assert get()["status"] == "failed"
    db.execute("UPDATE page_tasks SET status = 'done'")
    assert get()["status"] == "warnings"
    db.execute("DELETE FROM extraction_issues")
    assert get()["status"] == "ready"
    # A whole-document stage keeps the document processing even when every page is done.
    db.execute("INSERT INTO page_tasks (document_id, page_no, stage) VALUES (%s, 0, 'embed')", (doc,))
    assert get()["status"] == "processing"


@pytest.mark.parametrize("box", [[0, 0, 1.2, 1], [0, 0, 0, 1], [0.1, 0.1, 0.5], [-0.1, 0, 0.5, 0.5], [0, 0, None, 1]])
def test_database_rejects_invalid_boxes(upload, db, box):
    doc = upload(make_pdf(1)).json()["id"]
    sql = "INSERT INTO regions (document_id, page_no, type, seq, bbox, method) VALUES (%s, 1, 'text', 1, %s, 'text_layer')"
    db.execute(sql, (doc, [0.1, 0.1, 0.8, 0.9]))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(sql.replace("1, %s", "2, %s"), (doc, [None if v is None else float(v) for v in box]))


def test_delete_removes_the_document_its_files_and_its_answers(upload, client, db):
    doc, other = upload(make_pdf(2)).json(), upload(make_pdf(2, "Other")).json()
    storage = client.app.state.storage
    sha, kept = (db.execute("SELECT sha256 FROM documents WHERE id = %s", (d["id"],)).fetchone()[0] for d in (doc, other))
    for d in (doc, other):
        assert client.get(f"/api/documents/{d['id']}/pages/1/image").status_code == 200
    both = db.execute("INSERT INTO queries (question, document_ids) VALUES ('q', %s::uuid[]) RETURNING id", ([doc["id"], other["id"]],)).fetchone()[0]
    db.execute("INSERT INTO claims (query_id, seq, text, accepted) VALUES (%s, 0, 'secret', true)", (both,))
    db.execute("INSERT INTO queries (question, document_ids) VALUES ('keep', %s::uuid[])", ([other["id"]],))
    db.execute("INSERT INTO llm_cache (key, response, document_ids) VALUES ('mine', '{}', %s::uuid[]), ('keep', '{}', %s::uuid[]), ('old', '{}', NULL)",
               ([doc["id"], other["id"]], [other["id"]]))

    assert client.delete(f"/api/documents/{doc['id']}").status_code == 204
    assert [d["id"] for d in client.get("/api/documents").json()] == [other["id"]]
    for table in ("pages", "page_tasks"):
        assert db.execute(f"SELECT DISTINCT document_id::text FROM {table}").fetchall() == [(other["id"],)]
    assert count(db, "claims") == 0
    assert db.execute("SELECT question FROM queries").fetchall() == [("keep",)]
    assert db.execute("SELECT key FROM llm_cache").fetchall() == [("keep",)]
    assert not storage.pdf_path(sha).exists() and not (storage.root / "pages" / sha).exists()
    assert storage.pdf_path(kept).exists() and (storage.root / "pages" / kept).exists()
    assert client.get(f"/api/documents/{doc['id']}/pages/1/image").status_code == 404
    assert client.delete(f"/api/documents/{doc['id']}").status_code == 404
    assert upload(make_pdf(2)).status_code == 201  # it can be added again


def test_deleting_an_unknown_document(client):
    assert client.delete(f"/api/documents/{uuid4()}").status_code == 404

def test_delete_works_on_read_only_files_and_folders(upload, client, db):
    """OneDrive marks synced folders read-only."""
    doc = upload(make_pdf(1)).json()["id"]
    client.get(f"/api/documents/{doc}/pages/1/image")
    storage = client.app.state.storage
    sha = db.execute("SELECT sha256 FROM documents").fetchone()[0]
    folder = storage.root / "pages" / sha
    for path in (*folder.iterdir(), storage.pdf_path(sha), folder):
        path.chmod(0o500)
    assert client.delete(f"/api/documents/{doc}").status_code == 204
    assert not folder.exists() and not storage.pdf_path(sha).exists()


def test_folder_that_stays_does_not_fail_the_delete(upload, client, monkeypatch):
    doc = upload(make_pdf(1)).json()["id"]
    client.get(f"/api/documents/{doc}/pages/1/image")
    monkeypatch.setattr("app.storage.time.sleep", lambda _: None)

    def refuse(self):
        raise PermissionError("in use")

    monkeypatch.setattr("pathlib.Path.rmdir", refuse)
    assert client.delete(f"/api/documents/{doc}").status_code == 204


def test_delete_removes_the_embeddings(upload, client, db):
    doc, other = upload(make_pdf(1)).json()["id"], upload(make_pdf(1, "Other")).json()["id"]
    vector = "[" + ",".join(["0.1"] * 384) + "]"
    for d in (doc, other):
        db.execute("INSERT INTO chunks (document_id, seq, kind, section_path, text, embedding) VALUES (%s, 0, 'prose', '{}', 'words', %s::vector)", (d, vector))
    assert client.delete(f"/api/documents/{doc}").status_code == 204
    assert db.execute("SELECT document_id::text FROM chunks").fetchall() == [(other,)]