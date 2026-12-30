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
from .limiter import Limiter, RateLimited

log = logging.getLogger(__name__)
SWITCH_AFTER = 3  # seconds to wait for one provider's budget when another provider can answer


class LLMError(Exception):
    """No usable reply from any model."""


class Schema(BaseModel):
    """Base for reply formats. Strict JSON schema needs every field and no extras."""

    model_config = ConfigDict(extra="forbid")


T = TypeVar("T", bound=Schema)


@dataclass(frozen=True)
class Target:
    """A model at a provider."""

    model: str
    provider: str
    http: httpx.Client
    limiter: Limiter


class LLM:
    def __init__(self, settings: Settings, pool: ConnectionPool, transport: httpx.BaseTransport | None = None):
        self.pool = pool

        def target(model: str, url: str, key) -> Target:
            http = httpx.Client(base_url=url.rstrip("/") + "/", timeout=httpx.Timeout(45, connect=10), transport=transport,
                                headers={"Authorization": f"Bearer {key.get_secret_value()}"})
            host = http.base_url.host
            return Target(model, host, http, Limiter(pool, settings.llm_max_rpm, settings.llm_max_concurrency, settings.llm_reserved_interactive_rpm, host))

        self.targets = [target(settings.llm_model, settings.llm_base_url, settings.llm_api_key)]
        if settings.llm_fallback_model:
            own = settings.llm_fallback_base_url and settings.llm_fallback_api_key
            self.targets.append(target(settings.llm_fallback_model, settings.llm_fallback_base_url if own else settings.llm_base_url,
                                       settings.llm_fallback_api_key if own else settings.llm_api_key))

    def complete(self, reply: type[T], system: str, user: str, *, stage: str, image_png: bytes | None = None,
                 document_id: UUID | None = None, query_id: UUID | None = None, page_no: int | None = None,
                 interactive: bool = True, max_wait: float = 65) -> T:
        content: str | list = user
        if image_png:
            url = "data:image/png;base64," + base64.b64encode(image_png).decode()
            content = [{"type": "text", "text": user}, {"type": "image_url", "image_url": {"url": url}}]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        usage = dict(document_id=document_id, query_id=query_id, page_no=page_no, stage=stage)
        schema = reply.model_json_schema()

        problem: Exception | None = None
        for i, target in enumerate(self.targets):
            model = target.model
            elsewhere = any(t.provider != target.provider for t in self.targets[i + 1:])
            key = hashlib.sha256(json.dumps([model, schema, messages], sort_keys=True).encode()).hexdigest()
            cached = self._cached(key)
            if cached is not None:
                try:
                    result = reply.model_validate(cached)
                    self._record(usage, target, 0, 0, 0, "cached")
                    return result
                except ValidationError:
                    pass
            try:
                result = self._ask(target, reply, schema, messages, usage, interactive, min(max_wait, SWITCH_AFTER) if elsewhere else max_wait)
            except RateLimited as exc:
                if not elsewhere:
                    raise
                problem = exc
                continue
            except (LLMError, httpx.HTTPError) as exc:
                log.warning("%s failed for %s: %s", model, stage, exc or type(exc).__name__)
                problem = problem if isinstance(problem, RateLimited) else exc
                continue
            with self.pool.connection() as conn:
                conn.execute("INSERT INTO llm_cache (key, response) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                             (key, Jsonb(result.model_dump(mode="json"))))
            return result
        if isinstance(problem, RateLimited):
            raise problem  # the main provider only needs time, so waiting is the right answer
        raise LLMError("The AI service is not available right now.") from problem

    def _ask(self, target, reply, schema, messages, usage, interactive, max_wait):
        conversation = list(messages)
        for attempt in range(2):
            text = self._post(target, schema, conversation, usage, interactive, max_wait)
            try:
                return reply.model_validate_json(_strip_fence(text))
            except ValidationError as exc:
                if attempt:
                    raise LLMError(f"The reply did not match the expected format: {exc.error_count()} errors") from exc
                errors = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
                conversation += [{"role": "assistant", "content": text},
                                 {"role": "user", "content": f"That reply is not valid ({errors}). Reply again with only the corrected JSON."}]
        raise AssertionError("unreachable")

    def _post(self, target: Target, schema, messages, usage, interactive, max_wait) -> str:
        body = {
            "model": target.model, "messages": messages, "max_tokens": 4000,
            "response_format": {"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": schema}},
        }
        deadline = time.monotonic() + max_wait
        while True:
            slot = target.limiter.acquire(interactive, max(0.0, deadline - time.monotonic()))
            started = time.monotonic()
            tokens_in = tokens_out = 0
            outcome = "error"
            try:
                response = target.http.post("chat/completions", json=body)
                if response.status_code == 429:
                    outcome = "rate_limited"
                elif response.status_code >= 400:
                    raise LLMError(f"HTTP {response.status_code}: {response.text[:200]}")
                else:
                    data = response.json()
                    tokens = data.get("usage") or {}
                    tokens_in, tokens_out = tokens.get("prompt_tokens") or 0, tokens.get("completion_tokens") or 0
                    text = data["choices"][0]["message"]["content"]
                    if not text:
                        raise LLMError("The reply was empty")
                    outcome = "ok"
                    return text
            except httpx.TimeoutException:
                outcome = "timeout"
                raise
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise LLMError("The reply could not be read") from exc
            finally:
                target.limiter.release(slot)
                self._record(usage, target, tokens_in, tokens_out, round((time.monotonic() - started) * 1000), outcome)
            wait = _retry_after(response)
            target.limiter.pause(wait)
            if time.monotonic() + wait > deadline:
                raise RateLimited(wait)

    def _cached(self, key: str):
        with self.pool.connection() as conn:
            row = conn.execute("SELECT response FROM llm_cache WHERE key = %s", (key,)).fetchone()
        return row and row["response"]

    def _record(self, usage: dict, target: Target, tokens_in: int, tokens_out: int, ms: int, outcome: str) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO usage_events (document_id, query_id, page_no, stage, provider, model, input_tokens, output_tokens,"
                " latency_ms, outcome) VALUES (%(document_id)s, %(query_id)s, %(page_no)s, %(stage)s, %(provider)s, %(model)s,"
                " %(tokens_in)s, %(tokens_out)s, %(ms)s, %(outcome)s)",
                {**usage, "provider": target.provider, "model": target.model, "tokens_in": tokens_in, "tokens_out": tokens_out, "ms": ms, "outcome": outcome},
            )


def _retry_after(response: httpx.Response) -> float:
    if "retry-after" not in response.headers:  # Gemini puts the wait in the body instead
        if "PerDay" in response.text:
            return 3600.0  # the daily quota is used up, so check again in an hour
        if delay := re.search(r'"retryDelay":\s*"([\d.]+)s"', response.text):
            return min(max(float(delay[1]), 0.5), 3600)
    try:
        return min(max(float(response.headers.get("retry-after", 5)), 0.5), 3600)
    except ValueError:
        return 5.0


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text
