"""One LLM budget per key, shared by every process and kept in PostgreSQL.

It limits requests per minute, tokens per minute, tokens per day and calls at the same time.
Tokens are reserved before a call from an estimate, and corrected when the real number is known.
Ingestion may not use the share reserved for questions, so a large upload cannot block somebody
who is asking one.
"""

import random
import time
from datetime import datetime, timedelta, timezone

from psycopg_pool import ConnectionPool

CALL_LEASE_SECONDS = 120  # a crashed process frees its slot after this long
RECHECK_SECONDS = 900  # a used-up daily limit is checked again this often, because credit may have been added
_LOCK_ID = 730_104


class RateLimited(Exception):
    def __init__(self, retry_after: float, daily: bool = False, resets_in: float | None = None):
        super().__init__("Today's AI limit is used up." if daily else f"The LLM request budget is used up. Try again in {retry_after:.0f} seconds.")
        self.retry_after = retry_after
        self.daily = daily  # waiting a minute will not help
        self.resets_in = resets_in  # seconds until the daily limit starts again, if known


class Limiter:
    def __init__(self, pool: ConnectionPool, max_rpm: int, max_concurrency: int, reserved: int, provider: str = "",
                 max_tpm: int = 0, max_per_day: int = 0):
        self.pool, self.max_rpm, self.max_concurrency, self.provider = pool, max_rpm, max_concurrency, provider
        self.max_tpm, self.max_per_day = max_tpm, max_per_day
        self.reserved = min(reserved, max_rpm - 1)

    def acquire(self, interactive: bool, max_wait: float, tokens: int = 0) -> int:
        """Wait for a slot and return its id. Raises RateLimited after `max_wait` seconds."""
        deadline = time.monotonic() + max_wait
        while True:
            slot, wait = self._try(interactive, tokens)
            if slot is not None:
                return slot
            if time.monotonic() + wait > deadline:
                raise RateLimited(wait)
            time.sleep(wait + random.uniform(0, 0.2))

    def _try(self, interactive: bool, tokens: int) -> tuple[int | None, float]:
        rpm = self.max_rpm if interactive else self.max_rpm - self.reserved
        tpm = self.max_tpm if interactive else self.max_tpm * rpm // self.max_rpm
        slots = self.max_concurrency if interactive else max(1, self.max_concurrency - 1)
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
            pause = conn.execute(
                "SELECT extract(epoch FROM paused_until - clock_timestamp())::float8 AS wait, daily,"
                " extract(epoch FROM resets_at - clock_timestamp())::float8 AS resets_in"
                " FROM llm_pause WHERE provider = %s AND paused_until > clock_timestamp()", (self.provider,)).fetchone()
            if pause and pause["daily"]:
                raise RateLimited(pause["wait"], True, pause["resets_in"])
            if pause:
                return None, max(pause["wait"], 0.1)
            if self.max_per_day:
                used = conn.execute(
                    "SELECT COALESCE(sum(tokens), 0) AS n FROM llm_calls WHERE provider = %s"
                    " AND started_at >= date_trunc('day', clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'", (self.provider,)).fetchone()["n"]
                if used + tokens > self.max_per_day:
                    left = _until_midnight()
                    raise RateLimited(min(left, RECHECK_SECONDS), True, left)
            recent = conn.execute(
                "SELECT extract(epoch FROM started_at + interval '60 seconds' - clock_timestamp())::float8 AS frees_in, tokens"
                " FROM llm_calls WHERE provider = %s AND started_at > clock_timestamp() - interval '60 seconds' ORDER BY started_at", (self.provider,)).fetchall()
            wait = 0.0
            if len(recent) >= rpm:
                wait = recent[len(recent) - rpm]["frees_in"]
            if tpm:
                over = sum(r["tokens"] for r in recent) + tokens - tpm
                for r in recent:  # one call larger than the whole budget still runs, alone
                    if over <= 0:
                        break
                    if r["tokens"]:  # a refused call used nothing, so waiting for it gains nothing
                        over -= r["tokens"]
                        wait = max(wait, r["frees_in"])
            if wait > 0:
                return None, max(wait, 0.1)
            active = conn.execute("SELECT count(*) AS n FROM llm_calls WHERE provider = %s AND finished_at IS NULL AND lease_until > clock_timestamp()"
                                  " AND started_at > clock_timestamp() - interval '10 minutes'", (self.provider,)).fetchone()["n"]
            if active >= slots:
                return None, 0.4
            slot = conn.execute(
                "INSERT INTO llm_calls (provider, interactive, tokens, lease_until)"
                " VALUES (%s, %s, %s, clock_timestamp() + make_interval(secs => %s)) RETURNING id",
                (self.provider, interactive, tokens, CALL_LEASE_SECONDS),
            ).fetchone()
            conn.execute("DELETE FROM llm_calls WHERE started_at < clock_timestamp() - interval '25 hours'")
            return slot["id"], 0.0

    def release(self, slot: int, tokens: int | None = None) -> None:
        """Give the slot back. `tokens` replaces the estimate; without it, the estimate stays."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE llm_calls SET finished_at = clock_timestamp(), tokens = COALESCE(%s, tokens) WHERE id = %s", (tokens, slot))

    def pause(self, seconds: float, daily: bool = False, resets_in: float | None = None) -> None:
        """The provider said to slow down, so every process waits."""
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO llm_pause (provider, paused_until, daily, resets_at)"
                " VALUES (%s, clock_timestamp() + make_interval(secs => %s), %s, clock_timestamp() + make_interval(secs => %s))"
                " ON CONFLICT (provider) DO UPDATE SET paused_until = excluded.paused_until, daily = excluded.daily, resets_at = excluded.resets_at"
                " WHERE excluded.paused_until > llm_pause.paused_until",  # a late short pause must not shorten or relabel a daily one
                (self.provider, seconds, daily, resets_in),
            )


def _until_midnight() -> float:
    now = datetime.now(timezone.utc)
    return ((now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) - now).total_seconds()