"""The only place that calls the LLM: cache, shared budget, validation, repair and fallback."""

import base64
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import TypeVar
from uuid import UUID

import httpx
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, ValidationError

from ..config import Settings
from .limiter import RECHECK_SECONDS, Limiter, RateLimited
from .providers import Provider, detect

log = logging.getLogger(__name__)
SWITCH_AFTER = 3  # seconds to wait for one key's budget when another service can answer
MAX_PAUSE = 60  # a longer wait that is not a daily limit is checked again after a minute
MAX_OUTPUT = 1500  # the longest plan, answer or check so far used 785. Some services count this number, not the real length
THINKING_ROOM = 8000
IMAGE_TOKENS = 4000
_DAILY = re.compile(r"insufficient_quota|PerDay|per day|usage is used up|enforced_spend_limit|credit balance is too low|billing_error", re.I)


class LLMError(Exception):
    """No usable reply from any model."""


class BadKey(LLMError):
    """The service does not accept the key."""


class Truncated(LLMError):
    """The reply hit the output limit."""


class Schema(BaseModel):
    """Base for reply formats. Strict JSON schema needs every field and no extras."""

    model_config = ConfigDict(extra="forbid")


T = TypeVar("T", bound=Schema)


@dataclass(frozen=True)
class Target:
    """A model at a provider, with the budget of its key."""

    provider: Provider
    http: httpx.Client
    limiter: Limiter


class LLM:
    def __init__(self, settings: Settings, pool: ConnectionPool, transport: httpx.BaseTransport | None = None):
        self.pool = pool
        self.targets = []
        for p in detect(settings):
            key = p.key.get_secret_value().strip()
            headers = {"x-api-key": key, "anthropic-version": "2026-10-21"} if p.protocol == "claude" else {"Authorization": f"Bearer {key}"}
            http = httpx.Client(base_url=p.url.rstrip("/") + "/", timeout=httpx.Timeout(90 if p.thinks else 45, connect=10), transport=transport, headers=headers)
            self.targets.append(Target(p, http, Limiter(
                pool, settings.llm_max_rpm, settings.llm_max_concurrency, settings.llm_reserved_interactive_rpm, p.account,
                settings.llm_max_tpm, settings.llm_max_tokens_per_day)))
        log.info("AI services, in order: %s", ", ".join(f"{t.provider.name} ({t.provider.model})" for t in self.targets))

    def complete(self, reply: type[T], system: str, user: str, *, stage: str, image_png: bytes | None = None,
                 document_id: UUID | None = None, query_id: UUID | None = None, page_no: int | None = None,
                 interactive: bool = True, max_wait: float = 65, max_output: int = MAX_OUTPUT) -> T:
        """Ask each service in turn until one gives a valid reply."""
        content: str | list = user
        if image_png:
            url = "data:image/png;base64," + base64.b64encode(image_png).decode()
            content = [{"type": "text", "text": user}, {"type": "image_url", "image_url": {"url": url}}]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        usage = dict(document_id=document_id, query_id=query_id, page_no=page_no, stage=stage)
        schema = reply.model_json_schema()
        deadline = time.monotonic() + max_wait
        limited: dict[str, RateLimited] = {}  # by account
        errors: list[Exception] = []

        def attempt(target: Target, wait: float) -> T | None:
            model, account = target.provider.model, target.provider.account
            key = hashlib.sha256(json.dumps([model, schema, messages], sort_keys=True).encode()).hexdigest()
            cached = self._cached(key)
            if cached is not None:
                try:
                    result = reply.model_validate(cached)
                    self._record(usage, target, 0, 0, 0, "cached")
                    return result
                except ValidationError:
                    pass
            if account in limited and (wait <= SWITCH_AFTER or limited[account].retry_after > wait):
                return None  # another model with the same key shares its limit
            try:
                result = self._ask(target, reply, schema, messages, usage, interactive, wait, max_output)
            except RateLimited as exc:
                limited[account] = exc
                return None
            except (LLMError, httpx.HTTPError) as exc:
                log.warning("%s failed for %s: %s", model, stage, exc or type(exc).__name__)
                errors.append(exc)
                limited.pop(account, None)
                return None
            self._remember(key, result, document_id, query_id)
            return result

        several = len({t.provider.account for t in self.targets}) > 1
        for target in self.targets:
            left = max(0.0, deadline - time.monotonic())
            if (result := attempt(target, min(left, SWITCH_AFTER) if several else left)) is not None:
                return result
        if several:  # nobody could answer at once, so wait for the service that is free first
            waiting = [t for t in self.targets if t.provider.account in limited and not limited[t.provider.account].daily]
            for target in sorted(waiting, key=lambda t: limited[t.provider.account].retry_after):
                left = deadline - time.monotonic()
                if target.provider.account in limited and limited[target.provider.account].retry_after <= left:
                    if (result := attempt(target, left)) is not None:
                        return result
        if limited:
            raise min(limited.values(), key=lambda e: (e.daily, e.retry_after))  # it only needs time
        if errors and all(isinstance(e, BadKey) for e in errors):
            raise errors[0]
        raise LLMError("The AI service is not available right now.") from (errors[0] if errors else None)

    def _ask(self, target, reply, schema, messages, usage, interactive, max_wait, max_output):
        conversation = list(messages)
        room = THINKING_ROOM if target.provider.thinks else 0
        for attempt in range(2):
            try:
                text = self._post(target, schema, conversation, usage, interactive, max_wait, max_output, room)
                return reply.model_validate_json(_strip_fence(text))
            except Truncated:
                if attempt:
                    raise
                max_output, room = 2 * max_output, 2 * room  # the thinking may have used it up
            except ValidationError as exc:
                if attempt:
                    raise LLMError(f"The reply did not match the expected format: {exc.error_count()} errors") from exc
                errors = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
                conversation += [{"role": "assistant", "content": text},
                                 {"role": "user", "content": f"That reply is not valid ({errors}). Reply again with only the corrected JSON."}]
        raise AssertionError("unreachable")

    def _post(self, target: Target, schema, messages, usage, interactive, max_wait, max_output, room) -> str:
        path, body = _request(target.provider, schema, messages, max_output + room)
        estimate = _estimate(schema, messages) + max_output
        deadline = time.monotonic() + max_wait
        while True:
            slot = target.limiter.acquire(interactive, max(0.0, deadline - time.monotonic()), estimate)
            started = time.monotonic()
            tokens_in = tokens_out = 0
            used: int | None = 0  # a refused call costs nothing
            outcome = "error"
            try:
                response = target.http.post(path, json=body)
                busy = response.status_code == 429 or (response.status_code in (400, 402, 403) and _DAILY.search(response.text))
                if busy:
                    outcome = "rate_limited"
                elif response.status_code in (401, 403) or (response.status_code == 400 and re.search("API key (not valid|expired)", response.text)):
                    raise BadKey(f"{target.provider.host} does not accept the key")
                elif response.status_code >= 400:
                    raise LLMError(f"HTTP {response.status_code}: {response.text[:200]}")
                else:
                    used = None
                    text, stop, tokens_in, tokens_out = _read(target.provider, response.json())
                    used = tokens_in + tokens_out or None
                    if stop in ("length", "max_tokens"):
                        raise Truncated("The reply was cut off")
                    if stop in ("refusal", "schema_enforcement_failed", "content_filter") or not text:
                        raise LLMError(f"No usable reply ({stop or 'empty'})")
                    outcome = "ok"
                    return text
            except httpx.TimeoutException:
                outcome, used = "timeout", None  # it may have been counted, so the estimate stays
                raise
            except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
                raise LLMError("The reply could not be read") from exc
            finally:
                target.limiter.release(slot, used)
                self._record(usage, target, tokens_in, tokens_out, round((time.monotonic() - started) * 1000), outcome)
            wait, daily = _retry_after(response)
            log.warning("%s: %s: %.300s", target.provider.host, "daily limit used up" if daily else f"busy, asked to wait {wait or 5:.0f} s", response.text)
            if daily:
                pause = min(wait or RECHECK_SECONDS, RECHECK_SECONDS)  # it may start again sooner
                target.limiter.pause(pause, True, wait)
                raise RateLimited(pause, True, wait)
            wait = wait or 5.0
            target.limiter.pause(min(wait, MAX_PAUSE))
            if time.monotonic() + wait > deadline:
                raise RateLimited(wait)

    def _cached(self, key: str):
        with self.pool.connection() as conn:
            row = conn.execute("SELECT response FROM llm_cache WHERE key = %s", (key,)).fetchone()
        return row and row["response"]

    def _remember(self, key: str, result: Schema, document_id: UUID | None, query_id: UUID | None) -> None:
        """Cache a reply with the documents it is about. Skipped if one was deleted during the call."""
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO llm_cache (key, response, document_ids)"
                " SELECT %(key)s, %(response)s, COALESCE((SELECT document_ids FROM queries WHERE id = %(q)s), array_remove(ARRAY[%(d)s::uuid], NULL))"
                " WHERE (%(q)s::uuid IS NULL OR EXISTS (SELECT 1 FROM queries WHERE id = %(q)s))"
                " AND (%(d)s::uuid IS NULL OR EXISTS (SELECT 1 FROM documents WHERE id = %(d)s)) ON CONFLICT DO NOTHING",
                {"key": key, "response": Jsonb(result.model_dump(mode="json")), "q": query_id, "d": document_id})

    def _record(self, usage: dict, target: Target, tokens_in: int, tokens_out: int, ms: int, outcome: str) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO usage_events (document_id, query_id, page_no, stage, provider, model, input_tokens, output_tokens,"
                " latency_ms, outcome) VALUES ((SELECT id FROM documents WHERE id = %(document_id)s),"  # either may be deleted by now
                " (SELECT id FROM queries WHERE id = %(query_id)s), %(page_no)s, %(stage)s, %(provider)s, %(model)s,"
                " %(tokens_in)s, %(tokens_out)s, %(ms)s, %(outcome)s)",
                {**usage, "provider": target.provider.host, "model": target.provider.model, "tokens_in": tokens_in, "tokens_out": tokens_out, "ms": ms, "outcome": outcome},
            )


def _request(p: Provider, schema: dict, messages: list[dict], limit: int) -> tuple[str, dict]:
    """The same question in the format of each API."""
    if p.protocol != "claude":
        return "chat/completions", {
            "model": p.model, "messages": messages, p.limit_field: limit,
            "response_format": {"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": schema}},
        }
    turns = []
    for m in messages[1:]:
        content = m["content"]
        if isinstance(content, list):
            content = [part if part["type"] == "text" else {"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": part["image_url"]["url"].split(",", 1)[1]}} for part in content]
        turns.append({"role": m["role"], "content": content})
    return "messages", {"model": p.model, "max_tokens": limit, "system": messages[0]["content"], "messages": turns,
                        "output_config": {"format": {"type": "json_schema", "schema": schema}}}


def _read(p: Provider, data: dict) -> tuple[str, str | None, int, int]:
    """(text, why it stopped, input tokens, output tokens)"""
    tokens = data.get("usage") or {}
    if p.protocol == "claude":
        text = [c["text"] for c in data["content"] if c["type"] == "text"]  # thinking comes in blocks of its own
        cached = (tokens.get("cache_creation_input_tokens") or 0) + (tokens.get("cache_read_input_tokens") or 0)
        return text[-1] if text else "", data.get("stop_reason"), (tokens.get("input_tokens") or 0) + cached, tokens.get("output_tokens") or 0
    choice = data["choices"][0]
    return choice["message"].get("content") or "", choice.get("finish_reason"), tokens.get("prompt_tokens") or 0, tokens.get("completion_tokens") or 0


def _estimate(schema: dict, messages: list[dict]) -> int:
    """Input tokens, on the high side. The real number replaces it after the call."""
    parts = [p for m in messages for p in (m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}])]
    characters = len(json.dumps(schema)) + sum(len(p["text"]) for p in parts if p["type"] == "text")
    return characters // 3 + IMAGE_TOKENS * sum(p["type"] != "text" for p in parts)


def _retry_after(response: httpx.Response) -> tuple[float | None, bool]:
    """(seconds to wait if the service said so, whether a daily or paid limit is used up)"""
    daily = bool(_DAILY.search(response.text))
    wait = None
    try:
        wait = float(response.headers["retry-after"])
    except (KeyError, ValueError):
        if (delay := re.search(r'"retryDelay":\s*"([\d.]+)s"', response.text)) and not daily:  # Gemini puts it in the body
            wait = float(delay[1])
    return (min(max(wait, 0.5), 86_400) if wait is not None else None), daily


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text
