"""Document registration and the queries behind the library screen."""

import logging
from uuid import UUID

from psycopg import Connection
from psycopg.errors import DeadlockDetected
from psycopg_pool import ConnectionPool

from .storage import Storage, StoredPdf, content_hash, fingerprint

log = logging.getLogger(__name__)
SIMILAR_SHARE = 0.5  # tell the user when at least half of the pages are in another document

# One statement, so a page and its status are read from the same snapshot.
_SELECT = """
SELECT d.id, d.filename, d.company, d.title, d.fiscal_year, d.page_count, d.size_bytes, d.created_at,
       CASE
           WHEN s.statuses && ARRAY['pending', 'running'] OR w.unfinished THEN 'processing'
           WHEN 'failed' = ANY(s.statuses) OR w.failed THEN 'failed'
           WHEN 'warning' = ANY(s.statuses) THEN 'warnings'
           ELSE 'ready'
       END AS status,
       s.statuses AS pages,
       (SELECT count(*) FROM document_tables t WHERE t.document_id = d.id) AS tables,
       (SELECT count(*) FROM facts f WHERE f.document_id = d.id) AS facts,
       u.tokens, u.seconds, u.ai_calls, u.ai_errors, d.similar_pages,
       (SELECT concat_ws(', ', o.company, COALESCE(o.title, o.filename)) FROM documents o WHERE o.id = d.similar_to) AS similar_to,
       COALESCE((SELECT jsonb_agg(jsonb_build_object('page', i.page_no, 'severity', i.severity, 'type', i.type,
                     'title', i.title, 'detail', i.detail, 'retryable', i.retryable) ORDER BY i.page_no, i.id)
                 FROM (SELECT id, document_id, page_no, severity, type, title, detail, retryable FROM extraction_issues
                       UNION ALL  -- a failed whole-document stage is shown as page 0
                       SELECT id, document_id, 0, 'error', 'failed',
                              CASE stage WHEN 'embed' THEN 'Search index could not be built' ELSE 'Tables could not be organised' END,
                              COALESCE(last_error, ''), true
                       FROM page_tasks WHERE page_no = 0 AND status = 'failed') i
                 WHERE i.document_id = d.id), '[]') AS issues
FROM documents d
CROSS JOIN LATERAL (SELECT array_agg(status ORDER BY page_no) AS statuses
                    FROM page_status p WHERE p.document_id = d.id) s
CROSS JOIN LATERAL (SELECT COALESCE(bool_or(status IN ('pending', 'running')), false) AS unfinished,
                           COALESCE(bool_or(status = 'failed'), false) AS failed
                    FROM page_tasks t WHERE t.document_id = d.id AND t.page_no = 0) w
CROSS JOIN LATERAL (SELECT COALESCE(sum(input_tokens + output_tokens), 0)::bigint AS tokens,
                           round(COALESCE(sum(latency_ms), 0) / 1000.0)::int AS seconds,
                           count(*) FILTER (WHERE provider <> 'local' AND outcome <> 'cached') AS ai_calls,
                           count(*) FILTER (WHERE provider <> 'local' AND outcome IN ('error', 'timeout', 'rate_limited')) AS ai_errors
                    FROM usage_events e WHERE e.document_id = d.id) u
"""


def register(conn: Connection, pdf: StoredPdf, filename: str) -> tuple[UUID, str | None]:
    """Create the document with one page and one extract task per PDF page.

    Returns (id, None), or the existing id and why it is a duplicate: the same "file", or the
    same "content" in another file. Unique hashes make simultaneous uploads safe.
    """
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO documents (sha256, content_hash, filename, page_count, size_bytes) VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING id",
            (pdf.sha256, pdf.content_hash, filename, len(pdf.page_sizes), pdf.size_bytes),
        ).fetchone()
        if row is None:
            existing = conn.execute(
                "SELECT id, sha256 = %(sha)s AS same_file FROM documents WHERE sha256 = %(sha)s OR content_hash = %(content)s ORDER BY same_file DESC LIMIT 1",
                {"sha": pdf.sha256, "content": pdf.content_hash}).fetchone()
            return existing["id"], "file" if existing["same_file"] else "content"
        widths, heights = zip(*pdf.page_sizes)
        conn.execute(
            "INSERT INTO pages (document_id, page_no, width_pt, height_pt, content_hash)"
            " SELECT %s, n, w, h, c FROM unnest(%s::real[], %s::real[], %s::text[]) WITH ORDINALITY AS t(w, h, c, n)",
            (row["id"], list(widths), list(heights), pdf.page_hashes),
        )
        _note_similar(conn, row["id"])
        conn.execute(
            "INSERT INTO page_tasks (document_id, page_no, stage)"
            " SELECT document_id, page_no, 'extract' FROM pages WHERE document_id = %s ORDER BY page_no",
            (row["id"],),
        )
        return row["id"], None


def _note_similar(conn: Connection, document_id: UUID) -> None:
    """Remember the document that shares the most pages. It is only a note: both stay separate."""
    conn.execute(
        """
        UPDATE documents d SET similar_to = s.other, similar_pages = s.n
        FROM (SELECT o.document_id AS other, count(DISTINCT p.page_no) AS n
              FROM pages p JOIN pages o ON o.content_hash = p.content_hash AND o.document_id <> p.document_id
              WHERE p.document_id = %(id)s AND p.content_hash <> ''
              GROUP BY o.document_id ORDER BY n DESC, other LIMIT 1) s
        WHERE d.id = %(id)s AND s.n >= %(share)s * d.page_count
        """, {"id": document_id, "share": SIMILAR_SHARE})


def fill_fingerprints(pool: ConnectionPool, storage: Storage) -> None:
    """For documents uploaded before fingerprints existed. Runs once in the background."""
    with pool.connection() as conn:
        waiting = conn.execute("SELECT id, sha256 FROM documents d WHERE EXISTS (SELECT 1 FROM pages p WHERE p.document_id = d.id AND p.content_hash IS NULL)"
                               " ORDER BY created_at").fetchall()
    for doc in waiting:
        try:
            hashes = fingerprint(storage.pdf_path(doc["sha256"]))
            with pool.connection() as conn:
                conn.execute("UPDATE pages p SET content_hash = t.c FROM unnest(%s::text[]) WITH ORDINALITY AS t(c, n) WHERE p.document_id = %s AND p.page_no = t.n",
                             (hashes, doc["id"]))
                conn.execute("UPDATE documents SET content_hash = %(c)s WHERE id = %(id)s AND NOT EXISTS (SELECT 1 FROM documents WHERE content_hash = %(c)s)",
                             {"c": content_hash(hashes), "id": doc["id"]})
                _note_similar(conn, doc["id"])
        except Exception:
            log.exception("could not fingerprint document %s", doc["id"])


def delete(conn: Connection, document_id: UUID) -> str | None:
    """Remove a document and everything made from it. Returns its file hash, or None if it does not exist.

    Questions asked with this document selected go too, because their answers may repeat its text.
    A worker that is still busy with it finds its task gone and drops the result.
    """
    for attempt in range(3):
        try:
            with conn.transaction():
                conn.execute("SELECT 1 FROM page_tasks WHERE document_id = %s ORDER BY id FOR UPDATE", (document_id,))
                row = conn.execute("DELETE FROM documents WHERE id = %s RETURNING sha256", (document_id,)).fetchone()
                if row is not None:
                    conn.execute("DELETE FROM queries WHERE %s = ANY(document_ids)", (document_id,))
                    conn.execute("DELETE FROM llm_cache WHERE document_ids IS NULL OR %s = ANY(document_ids)", (document_id,))
            return row and row["sha256"]
        except DeadlockDetected:  # a worker was saving at the same moment
            if attempt == 2:
                raise


def list_documents(conn: Connection) -> list[dict]:
    return conn.execute(_SELECT + " ORDER BY d.created_at DESC, d.id").fetchall()


def get_document(conn: Connection, document_id: UUID) -> dict | None:
    return conn.execute(_SELECT + " WHERE d.id = %s", (document_id,)).fetchone()


def page_file(conn: Connection, document_id: UUID, page_no: int) -> str | None:
    """Hash of the document that owns this page, or None if the page does not exist."""
    row = conn.execute(
        "SELECT d.sha256 FROM documents d JOIN pages p ON p.document_id = d.id WHERE d.id = %s AND p.page_no = %s",
        (document_id, page_no),
    ).fetchone()
    return row and row["sha256"]
