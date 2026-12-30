"""Connection pool and migrations. Run migrations with: python -m app.db"""

import hashlib
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import get_settings

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
_LOCK_ID = 730_103  # any constant; stops two processes migrating at once


def create_pool(url: str, max_size: int = 10) -> ConnectionPool:
    """The pool opens on first use as a context manager, or with open()."""
    return ConnectionPool(
        url, min_size=1, max_size=max_size, timeout=10, open=False,
        kwargs={"row_factory": dict_row}, check=ConnectionPool.check_connection,
    )


def migrate(url: str, directory: Path = MIGRATIONS) -> list[str]:
    """Apply new .sql files in order, each in its own transaction. Returns those applied."""
    applied = []
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY,"
            " checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = dict(conn.execute("SELECT name, checksum FROM schema_migrations").fetchall())
        for path in sorted(directory.glob("*.sql")):
            sql = path.read_text(encoding="utf-8")  # normalises line endings
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if path.name in done:
                if done[path.name] != checksum:
                    raise RuntimeError(f"{path.name} changed after it was applied. Add a new migration instead.")
                continue
            with conn.transaction():
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)", (path.name, checksum))
            applied.append(path.name)
    return applied


if __name__ == "__main__":
    print("Applied:", ", ".join(migrate(get_settings().database_url)) or "nothing new")
