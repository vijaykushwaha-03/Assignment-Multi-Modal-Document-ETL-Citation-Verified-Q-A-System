"""One LLM budget per provider, shared by every process and kept in PostgreSQL.

Ingestion may not use the last `reserved` requests per minute or the last concurrency slot,
so a large upload cannot block somebody asking a question.
"""

import random
import time

from psycopg_pool import ConnectionPool

CALL_LEASE_SECONDS = 120  # a crashed process frees its slot after this long
_LOCK_ID = 730_104


class RateLimited(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"The LLM request budget is used up. Try again in {retry_after:.0f} seconds.")
        self.retry_after = retry_after


class Limiter:
    def __init__(self, pool: ConnectionPool, max_rpm: int, max_concurrency: int, reserved: int, provider: str = ""):
        self.pool, self.max_rpm, self.max_concurrency, self.provider = pool, max_rpm, max_concurrency, provider
        self.reserved = min(reserved, max_rpm - 1)

    def acquire(self, interactive: bool, max_wait: float) -> int:
        """Wait for a slot and return its id. Raises RateLimited after `max_wait` seconds."""
        deadline = time.monotonic() + max_wait
        while True:
            slot, wait = self._try(interactive)
            if slot is not None:
                return slot
            if time.monotonic() + wait > deadline:
                raise RateLimited(wait)
            time.sleep(wait + random.uniform(0, 0.2))

    def _try(self, interactive: bool) -> tuple[int | None, float]:
        rpm = self.max_rpm if interactive else self.max_rpm - self.reserved
        slots = self.max_concurrency if interactive else max(1, self.max_concurrency - 1)
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
            row = conn.execute(
                """
                SELECT count(*) FILTER (WHERE started_at > clock_timestamp() - interval '60 seconds') AS recent,
                       count(*) FILTER (WHERE finished_at IS NULL AND lease_until > clock_timestamp()) AS active,
                       COALESCE((SELECT extract(epoch FROM greatest(paused_until, clock_timestamp()) - clock_timestamp())
                                 FROM llm_pause WHERE provider = %(provider)s), 0)::float8 AS paused,
                       (SELECT extract(epoch FROM started_at + interval '60 seconds' - clock_timestamp())::float8
                        FROM llm_calls WHERE provider = %(provider)s AND started_at > clock_timestamp() - interval '60 seconds'
                        ORDER BY started_at DESC OFFSET %(skip)s LIMIT 1) AS frees_in
                FROM llm_calls WHERE provider = %(provider)s AND started_at > clock_timestamp() - interval '10 minutes'
                """,
                {"provider": self.provider, "skip": rpm - 1},
            ).fetchone()
            if row["paused"] > 0:
                return None, max(row["paused"], 0.1)
            if row["recent"] >= rpm:
                return None, max(row["frees_in"] or 1.0, 0.1)
            if row["active"] >= slots:
                return None, 0.4
            slot = conn.execute(
                "INSERT INTO llm_calls (provider, interactive, lease_until)"
                " VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s)) RETURNING id",
                (self.provider, interactive, CALL_LEASE_SECONDS),
            ).fetchone()
            conn.execute("DELETE FROM llm_calls WHERE started_at < clock_timestamp() - interval '1 hour'")
            return slot["id"], 0.0

    def release(self, slot: int) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE llm_calls SET finished_at = clock_timestamp() WHERE id = %s", (slot,))

    def pause(self, seconds: float) -> None:
        """The provider said to slow down, so every process waits."""
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO llm_pause (provider, paused_until) VALUES (%s, clock_timestamp() + make_interval(secs => %s))"
                " ON CONFLICT (provider) DO UPDATE SET paused_until = greatest(llm_pause.paused_until, excluded.paused_until)",
                (self.provider, seconds),
            )
