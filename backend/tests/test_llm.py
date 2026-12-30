"""The LLM client against a fake provider: limits, caching, repair and fallback."""

import json
import threading
import time

import httpx
import pytest
from app.llm.client import LLMError, Schema
from app.llm.limiter import Limiter, RateLimited
from pydantic import SecretStr

from conftest import make_pdf


class Reply(Schema):
    answer: str


def ok(text='{"answer": "yes"}'):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})


def ask(llm, **kw):
    return llm.complete(Reply, "system", "question", stage="test", **kw).answer


def test_reply_is_cached_and_usage_recorded(make_llm, db):
    calls = []
    llm = make_llm(lambda r: calls.append(json.loads(r.content)) or ok())
    assert ask(llm) == ask(llm) == "yes"
    assert len(calls) == 1 and calls[0]["model"] == "main" and calls[0]["response_format"]["json_schema"]["strict"]
    assert db.execute("SELECT outcome, input_tokens, output_tokens FROM usage_events ORDER BY id").fetchall()[-2:] == [("ok", 10, 5), ("cached", 0, 0)]


def test_429_waits_for_retry_after(make_llm, db):
    times = []

    def handler(_):
        times.append(time.monotonic())
        return httpx.Response(429, headers={"retry-after": "1"}) if len(times) == 1 else ok()

    assert ask(make_llm(handler)) == "yes"
    assert times[1] - times[0] >= 0.95


def test_long_429_is_reported_not_slept(make_llm):
    llm = make_llm(lambda _: httpx.Response(429, headers={"retry-after": "900"}))
    started = time.monotonic()
    with pytest.raises(RateLimited) as error:
        ask(llm, max_wait=2)
    assert error.value.retry_after == 900 and time.monotonic() - started < 2
    with pytest.raises(RateLimited):  # every other process now waits as well
        Limiter(llm.pool, 10, 2, 4, llm.targets[0].provider.account).acquire(True, 0)


def test_invalid_reply_is_repaired_once(make_llm):
    replies = [ok('{"wrong": 1}'), ok('```json\n{"answer": "fixed"}\n```')]
    seen = []
    llm = make_llm(lambda r: seen.append(json.loads(r.content)["messages"]) or replies.pop(0))
    assert ask(llm) == "fixed" and "not valid" in seen[1][-1]["content"]


def test_fallback_model_is_used(make_llm):
    models = []

    def handler(r):
        models.append(json.loads(r.content)["model"])
        return httpx.Response(503) if models[-1] == "main" else ok()

    assert ask(make_llm(handler, llm_fallback_model="backup")) == "yes" and models == ["main", "backup"]


SECOND = {"llm_fallback_model": "backup", "llm_fallback_base_url": "https://two.test/v1", "llm_fallback_api_key": SecretStr("second-key")}


@pytest.mark.parametrize("limit", [
    httpx.Response(429, headers={"retry-after": "40"}),
    httpx.Response(429, text='[{"error": {"details": [{"retryDelay": "40s"}]}}]'),
    httpx.Response(429, text='[{"error": {"quotaId": "GenerateRequestsPerDayPerProject-FreeTier"}}]'),
])
def test_rate_limited_provider_is_replaced_at_once(make_llm, db, limit):
    seen = []

    def handler(r):
        seen.append((r.url.host, r.headers["authorization"]))
        return limit if r.url.host == "one.test" else ok()

    llm, started = make_llm(handler, **SECOND), time.monotonic()
    assert ask(llm) == "yes" and time.monotonic() - started < 3
    assert [h for h, _ in seen] == ["one.test", "two.test"] and seen[1][1] == "Bearer second-key"  # each key goes only to its own provider
    assert seen[0][1] != "Bearer second-key"
    llm.complete(Reply, "system", "another question", stage="test")
    assert [h for h, _ in seen] == ["one.test", "two.test", "two.test"]  # the paused provider is not called again
    assert db.execute("SELECT provider FROM usage_events ORDER BY id DESC LIMIT 1").fetchone() == ("two.test",)


def test_rate_limit_is_reported_when_the_second_provider_is_down(make_llm):
    llm = make_llm(lambda r: httpx.Response(429, headers={"retry-after": "40"}) if r.url.host == "one.test" else httpx.Response(500), **SECOND)
    with pytest.raises(RateLimited):  # a page then waits in the queue instead of failing
        ask(llm, max_wait=5)


def test_error_when_every_model_fails(make_llm):
    with pytest.raises(LLMError):
        ask(make_llm(lambda _: httpx.Response(500), llm_fallback_model="backup"))


def test_budget_is_reserved_for_questions(pool):
    limiter = Limiter(pool, max_rpm=5, max_concurrency=2, reserved=2)
    for _ in range(3):
        limiter.release(limiter.acquire(False, 0))
    with pytest.raises(RateLimited):
        limiter.acquire(False, 0)  # ingestion has used its share
    for _ in range(2):
        limiter.release(limiter.acquire(True, 0))
    with pytest.raises(RateLimited) as error:
        limiter.acquire(True, 0)
    assert 50 < error.value.retry_after <= 60


def test_concurrency_limit_is_shared(pool, db):
    limiters = [Limiter(pool, 100, 2, 4) for _ in range(6)]
    active, peak, lock = 0, 0, threading.Lock()

    def work(limiter):
        nonlocal active, peak
        slot = limiter.acquire(True, 20)
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.15)
        with lock:
            active -= 1
        limiter.release(slot)

    threads = [threading.Thread(target=work, args=(x,)) for x in limiters]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert peak == 2
    slot = limiters[0].acquire(False, 0)
    with pytest.raises(RateLimited):
        limiters[1].acquire(False, 0)  # ingestion may only use one of the two slots
    db.execute("UPDATE llm_calls SET lease_until = now() - interval '1 second' WHERE id = %s", (slot,))
    limiters[1].acquire(False, 0)  # a crashed caller does not hold its slot for ever


def test_reply_is_not_cached_when_the_document_is_deleted_meanwhile(make_llm, upload, client, db):
    doc = upload(make_pdf(1)).json()["id"]

    def handler(_):
        client.delete(f"/api/documents/{doc}")
        return ok()

    assert ask(make_llm(handler), document_id=doc) == "yes"
    assert db.execute("SELECT count(*) FROM llm_cache").fetchone()[0] == 0


def test_cached_reply_remembers_its_documents(make_llm, upload, db):
    doc = upload(make_pdf(1)).json()["id"]
    query = db.execute("INSERT INTO queries (question, document_ids) VALUES ('q', %s::uuid[]) RETURNING id", ([doc],)).fetchone()[0]
    ask(make_llm(lambda _: ok()), query_id=query)
    assert db.execute("SELECT document_ids::text[] FROM llm_cache").fetchone()[0] == [doc]


def test_busy_provider_is_waited_for_when_the_other_one_fails(make_llm, monkeypatch):
    monkeypatch.setattr("app.llm.client.SWITCH_AFTER", 0.3)
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "two.test":
            return httpx.Response(503)
        return httpx.Response(429, headers={"retry-after": "1"}) if len(seen) == 1 else ok()

    assert ask(make_llm(handler, **SECOND)) == "yes"
    assert seen == ["one.test", "two.test", "one.test"]


def test_a_very_long_wait_is_checked_again_after_a_minute(make_llm, db):
    llm = make_llm(lambda _: httpx.Response(429, headers={"retry-after": "3600"}))
    with pytest.raises(RateLimited):
        ask(llm, max_wait=1)
    left = db.execute("SELECT extract(epoch FROM paused_until - clock_timestamp())::float8 FROM llm_pause").fetchone()[0]
    assert 50 < left <= 60