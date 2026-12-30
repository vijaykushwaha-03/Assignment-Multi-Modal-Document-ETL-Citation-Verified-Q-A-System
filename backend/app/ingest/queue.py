"""The job queue. A task's output and its "done" mark are committed in one transaction."""

import random
from dataclasses import dataclass
from uuid import UUID

from psycopg import Connection

LEASE = "90 seconds"
MAX_ATTEMPTS = 5
DOCUMENT_STAGES = {"extract": "structure", "structure": "embed"}  # what follows each stage


class LostLease(Exception):
    """Another worker owns this task now, so this result must be thrown away."""


@dataclass(frozen=True)
class Task:
    id: int
    document_id: UUID
    page_no: int
    stage: str
    attempt: int
    worker_id: str


def claim(conn: Connection, worker_id: str) -> Task | None:
    """Take the next task. Documents with fewer running pages go first, so a long file cannot
    starve a short one. Tasks whose worker died are taken again when the lease ends."""
    row = conn.execute(
        """
        UPDATE page_tasks SET status = 'running', worker_id = %s, attempt = attempt + 1,
               lease_until = now() + %s::interval, started_at = now(), finished_at = NULL
        WHERE id = (
            SELECT t.id FROM page_tasks t
            WHERE (t.status = 'pending' AND t.run_after <= now()) OR (t.status = 'running' AND t.lease_until < now())
            ORDER BY t.priority,
                     (SELECT count(*) FROM page_tasks r WHERE r.document_id = t.document_id AND r.status = 'running' AND r.lease_until >= now()),
                     t.id
            FOR UPDATE SKIP LOCKED LIMIT 1)
        RETURNING id, document_id, page_no, stage, attempt, worker_id
        """, (worker_id, LEASE)).fetchone()
    return Task(**row) if row else None


def renew(conn: Connection, task: Task) -> bool:
    return conn.execute(
        "UPDATE page_tasks SET lease_until = now() + %s::interval WHERE id = %s AND worker_id = %s AND attempt = %s AND status = 'running'",
        (LEASE, task.id, task.worker_id, task.attempt)).rowcount == 1


def check_owner(conn: Connection, task: Task) -> None:
    """Locks the task until the transaction ends. Call before writing any output."""
    row = conn.execute(
        "SELECT 1 FROM page_tasks WHERE id = %s AND worker_id = %s AND attempt = %s AND status = 'running' FOR UPDATE",
        (task.id, task.worker_id, task.attempt)).fetchone()
    if row is None:
        raise LostLease(f"{task.stage} page {task.page_no}")


def finish(conn: Connection, task: Task) -> None:
    conn.execute(
        "UPDATE page_tasks SET status = 'done', last_error = NULL, finished_at = now(), worker_id = NULL, lease_until = NULL WHERE id = %s",
        (task.id,))
    _start_next_stage(conn, task)


def _start_next_stage(conn: Connection, task: Task) -> None:
    following = DOCUMENT_STAGES.get(task.stage)
    if not following:
        return
    # The document lock makes the last two pages finish one after the other, so exactly one
    # of them sees that nothing is left. Failed pages do not hold the document back.
    # NO KEY UPDATE, because every insert above holds a KEY SHARE lock on the same row and a
    # plain FOR UPDATE would deadlock two workers on one document.
    conn.execute("SELECT 1 FROM documents WHERE id = %s FOR NO KEY UPDATE", (task.document_id,))
    left = conn.execute(
        "SELECT count(*) AS n FROM page_tasks WHERE document_id = %s AND stage = %s AND status IN ('pending', 'running')",
        (task.document_id, task.stage)).fetchone()["n"]
    if left == 0:
        conn.execute(
            "INSERT INTO page_tasks (document_id, page_no, stage, priority) VALUES (%s, 0, %s, 50)"
            " ON CONFLICT (document_id, stage, page_no) DO UPDATE SET status = 'pending', attempt = 0, run_after = now(),"
            " worker_id = NULL, lease_until = NULL, last_error = NULL", (task.document_id, following))


def postpone(conn: Connection, task: Task, seconds: float, message: str) -> None:
    """Rate limited: wait, and do not count this as a failed attempt."""
    conn.execute(
        "UPDATE page_tasks SET status = 'pending', attempt = attempt - 1, run_after = now() + make_interval(secs => %s),"
        " worker_id = NULL, lease_until = NULL, last_error = %s WHERE id = %s", (seconds, message[:500], task.id))


def fail(conn: Connection, task: Task, message: str, permanent: bool) -> bool:
    """Schedule another attempt, or give up. Returns True when the task has given up."""
    if not permanent and task.attempt < MAX_ATTEMPTS:
        delay = min(120, 2 ** task.attempt) * random.uniform(0.75, 1.25)
        conn.execute(
            "UPDATE page_tasks SET status = 'pending', run_after = now() + make_interval(secs => %s), worker_id = NULL,"
            " lease_until = NULL, last_error = %s WHERE id = %s", (delay, message[:500], task.id))
        return False
    conn.execute(
        "UPDATE page_tasks SET status = 'failed', finished_at = now(), worker_id = NULL, lease_until = NULL, last_error = %s WHERE id = %s",
        (message[:500], task.id))
    if task.page_no:
        conn.execute("DELETE FROM extraction_issues WHERE document_id = %s AND page_no = %s AND stage = 'extract'", (task.document_id, task.page_no))
        conn.execute(
            "INSERT INTO extraction_issues (document_id, page_no, severity, type, title, detail, retryable)"
            " VALUES (%s, %s, 'error', 'failed', 'Page could not be processed', %s, true)",
            (task.document_id, task.page_no, f"Stopped after {task.attempt} {'attempt' if task.attempt == 1 else 'attempts'}. {message[:300]}"))
        _start_next_stage(conn, task)
    return True


def retry(conn: Connection, document_id: UUID, page_no: int | None) -> int:
    """Queue failed work again. With a page number, a page that finished with warnings can be redone too."""
    allowed = "status = 'failed'" if page_no is None else "status IN ('failed', 'done') AND page_no = %(page)s"
    return conn.execute(
        f"UPDATE page_tasks SET status = 'pending', attempt = 0, run_after = now(), last_error = NULL, priority = 10"
        f" WHERE document_id = %(doc)s AND {allowed}", {"doc": document_id, "page": page_no}).rowcount


def read_again(conn: Connection, name: str) -> list[str]:
    """Queue every page of finished documents again. Returns the file names."""
    rows = conn.execute(
        "UPDATE page_tasks t SET status = 'pending', attempt = 0, run_after = now(), last_error = NULL, priority = 10 FROM documents d"
        " WHERE d.id = t.document_id AND t.stage = 'extract' AND strpos(lower(d.filename), lower(%s)) > 0"
        " AND NOT EXISTS (SELECT 1 FROM page_tasks x WHERE x.document_id = d.id AND x.status IN ('pending', 'running'))"
        " RETURNING d.filename", (name,)).fetchall()
    return sorted({r["filename"] for r in rows})