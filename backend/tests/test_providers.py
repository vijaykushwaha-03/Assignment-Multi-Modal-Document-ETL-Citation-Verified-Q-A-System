"""Services found by their keys, the limits of each key, and the API of each service. The network is fake."""

import base64
import json
import time

import httpx
import pytest
from app.llm import client as llm_client
from app.llm.client import BadKey, LLMError
from app.llm.limiter import Limiter, RateLimited
from app.llm.providers import detect
from app.qa.answer import _limit_text
from pydantic import SecretStr

from conftest import NO_KEYS, SETTINGS
from test_llm import SECOND, Reply, ask, ok

KEYS = {n: SecretStr(f"{n}-key") for n in ("openai", "anthropic", "gemini")}
OPENAI, CLAUDE, GEMINI = ({f"{n}_api_key": k} for n, k in KEYS.items())
CLAUDE_ONLY = NO_KEYS | CLAUDE | {"anthropic_model": "claude-test"}


def names(**settings):
    return [p.name for p in detect(SETTINGS.model_copy(update=settings))]


def claude(text='{"answer": "yes"}', stop="end_turn", **more):
    blocks = [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "draft"}, {"type": "text", "text": text}]
    return httpx.Response(200, json={"content": blocks, "stop_reason": stop, "usage": {"input_tokens": 10, "output_tokens": 5, **more}})


# ------------------------------------------------ which services are used

def test_every_key_adds_a_service_and_the_order_can_be_set():
    every = OPENAI | CLAUDE | GEMINI | SECOND
    assert names(**every) == ["main", "fallback", "openai", "claude", "gemini"]
    assert names(**every, llm_order="Claude, openai") == ["claude", "openai", "main", "fallback", "gemini"]
    assert names(**every, llm_order="anthropic")[0] == "claude"
    with pytest.raises(ValueError, match="unknown name: cluade"):
        names(**every, llm_order="cluade")
    assert names(**NO_KEYS | GEMINI) == ["gemini"]


@pytest.mark.parametrize("value", ["", "  ", "replace-with-your-key"])
def test_blank_and_example_keys_are_ignored(value):
    assert names(openai_api_key=SecretStr(value), llm_fallback_model="x", llm_fallback_base_url="https://two.test", llm_fallback_api_key=SecretStr(value)) == ["main"]


def test_second_key_at_the_same_address():
    main, fallback = detect(SETTINGS.model_copy(update={"llm_fallback_model": "backup", "llm_fallback_api_key": SecretStr("second-key")}))
    assert main.url == fallback.url and main.account != fallback.account


# ------------------------------------------------ limits belong to a key

def test_new_key_is_not_held_back_by_the_old_one(make_llm, db):
    used_up = httpx.Response(429, text="insufficient_quota")
    handler = lambda r: used_up if r.headers["authorization"] == "Bearer first-key" else ok()
    with pytest.raises(RateLimited):
        ask(make_llm(handler))
    assert ask(make_llm(handler, llm_api_key=SecretStr("new-key"))) == "yes"
    assert db.execute("SELECT provider FROM usage_events ORDER BY id DESC LIMIT 2").fetchall() == [("one.test",)] * 2
    accounts = [a for a, in db.execute("SELECT DISTINCT provider FROM llm_calls").fetchall()]
    assert len(accounts) == 2 and all(a.startswith("one.test#") and "key" not in a for a in accounts)


def test_tokens_are_reserved_first_and_corrected_after(make_llm, db):
    reserved = []

    def handler(_):
        reserved.append(db.execute("SELECT tokens FROM llm_calls").fetchone()[0])
        return ok()

    ask(make_llm(handler), max_output=700)
    assert 700 < reserved[0] < 1500 and db.execute("SELECT tokens FROM llm_calls").fetchone() == (15,)


@pytest.mark.parametrize("reply, stays", [(httpx.Response(500), False), (httpx.Response(200, text="not json"), True)])
def test_a_refused_call_costs_nothing_but_an_unreadable_one_may(make_llm, db, reply, stays):
    with pytest.raises(LLMError):
        ask(make_llm(lambda _: reply))
    assert (db.execute("SELECT tokens FROM llm_calls").fetchone()[0] > 0) is stays


def limiter(pool, **limits):
    return Limiter(pool, 10, 2, 4, "test", **limits)


def spend(l, tokens, interactive=True):
    l.release(l.acquire(interactive, 0, tokens))


def test_tokens_per_minute(pool):
    l = limiter(pool, max_tpm=1000)
    spend(l, 600, interactive=False)  # its share is 6 of 10
    with pytest.raises(RateLimited):
        spend(l, 1, interactive=False)
    spend(l, 400)
    with pytest.raises(RateLimited) as error:
        spend(l, 1)
    assert 50 < error.value.retry_after <= 60 and not error.value.daily


def test_call_larger_than_the_budget_runs_when_nothing_else_is_counted(pool):
    l = limiter(pool, max_tpm=1000)
    l.release(l.acquire(True, 0, 1500), 0)  # refused by the service, so nothing was used
    spend(l, 5000)
    with pytest.raises(RateLimited):
        spend(l, 5000)


def test_tokens_per_day_start_again_at_midnight_utc(pool, db):
    l = limiter(pool, max_per_day=1000)
    spend(l, 900)
    with pytest.raises(RateLimited) as error:
        spend(l, 200)
    assert error.value.daily and 0 < error.value.resets_in <= 86_400 and error.value.retry_after <= 900
    db.execute("UPDATE llm_calls SET started_at = date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' - interval '1 second'")
    spend(l, 200)


def test_zero_means_no_token_limit(pool):
    for _ in range(3):
        spend(limiter(pool), 10**8)


def test_late_short_pause_does_not_hide_a_daily_one(pool):
    l = limiter(pool)
    l.pause(900, True, 20_000)
    l.pause(5)
    with pytest.raises(RateLimited) as error:
        l.acquire(True, 0)
    assert error.value.daily and 19_000 < error.value.resets_in <= 20_000


# ------------------------------------------------ used-up daily limits

@pytest.mark.parametrize("settings, reply, resets_in", [
    ({}, httpx.Response(429, headers={"retry-after": "20700"}, json={"error": {"code": "insufficient_quota"}}), 20_700),
    (NO_KEYS | GEMINI, httpx.Response(429, text='[{"error": {"details": [{"quotaId": "GenerateRequestsPerDayPerProject-FreeTier"}, {"retryDelay": "31s"}]}}]'), None),
    (NO_KEYS | OPENAI, httpx.Response(429, json={"error": {"code": "insufficient_quota"}}), None),
    (CLAUDE_ONLY, httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": "Your credit balance is too low to access the API."}}), None),
    (CLAUDE_ONLY, httpx.Response(402, json={"error": {"type": "billing_error", "message": "Payment problem"}}), None),
])
def test_daily_limit_pauses_the_key_for_15_minutes(make_llm, db, settings, reply, resets_in):
    calls = []
    llm = make_llm(lambda r: calls.append(r) or reply, **settings)
    for _ in range(2):  # the second time it is known without asking
        with pytest.raises(RateLimited) as error:
            ask(llm)
        assert error.value.daily and error.value.retry_after == pytest.approx(900, abs=5)
        assert error.value.resets_in == (resets_in and pytest.approx(resets_in, abs=5))
    assert len(calls) == 1
    assert db.execute("SELECT daily, paused_until - now() BETWEEN interval '14 minutes' AND interval '15 minutes' FROM llm_pause").fetchall() == [(True, True)]


def test_daily_limit_that_ends_soon_is_not_kept_for_15_minutes(make_llm):
    with pytest.raises(RateLimited) as error:
        ask(make_llm(lambda _: httpx.Response(429, headers={"retry-after": "90"}, text="insufficient_quota")))
    assert error.value.daily and error.value.retry_after == 90


def test_another_service_takes_over_at_once(make_llm):
    hosts = []

    def handler(r):
        hosts.append(r.url.host)
        return claude() if r.url.host == "api.anthropic.com" else httpx.Response(429, headers={"retry-after": "20700"}, text="insufficient_quota")

    started = time.monotonic()
    assert ask(make_llm(handler, **CLAUDE)) == "yes" and time.monotonic() - started < 2
    assert hosts == ["one.test", "api.anthropic.com"]


@pytest.mark.parametrize("resets_in, text", [
    (20_700, "Today's AI limit is used up. It resets in about 5 h 45 min."), (600, "Today's AI limit is used up. It resets in about 10 min."),
    (3599, "Today's AI limit is used up. It resets in about 1 h 0 min."), (10, "Today's AI limit is used up. It resets in about 1 min."),
    (None, "Today's AI limit is used up. To continue"),
])
def test_what_the_user_reads(resets_in, text):
    assert _limit_text(RateLimited(900, True, resets_in)).startswith(text)


@pytest.mark.parametrize("reply, text", [
    (httpx.Response(429, headers={"retry-after": "20700"}, text="insufficient_quota"), "It resets in about 5 h 45 min."),
    (httpx.Response(401), ".env"), (httpx.Response(500), "isn't responding"),
])
def test_a_question_ends_with_the_reason(make_llm, client, upload, reply, text):
    from conftest import make_pdf

    doc = upload(make_pdf(1)).json()["id"]
    client.app.state.llm = make_llm(lambda _: reply)
    body = client.post("/api/ask", json={"question": "What is this?", "document_ids": [doc]}).text
    error = next(e for line in body.splitlines() if line.startswith("data: ") and (e := json.loads(line[6:]))["type"] == "error")
    assert text in error["text"]


# ------------------------------------------------ keys that are not accepted

@pytest.mark.parametrize("reply", [httpx.Response(401), httpx.Response(403), httpx.Response(400, text="API key not valid. Please pass a valid API key.")])
def test_bad_key(make_llm, reply):
    with pytest.raises(BadKey):
        ask(make_llm(lambda _: reply, **SECOND))
    assert ask(make_llm(lambda r: reply if r.url.host == "one.test" else ok(), **SECOND)) == "yes"
    with pytest.raises(LLMError) as error:  # the other service is only down, so the keys are not the whole problem
        llm = make_llm(lambda r: reply if r.url.host == "one.test" else httpx.Response(500), **SECOND)
        llm.complete(Reply, "system", "another question", stage="test")
    assert not isinstance(error.value, BadKey)


# ------------------------------------------------ the format of each API

def test_claude_messages_api(make_llm, db):
    seen = []
    llm = make_llm(lambda r: seen.append(r) or claude(cache_read_input_tokens=3, cache_creation_input_tokens=None), **CLAUDE_ONLY)
    assert ask(llm, image_png=b"png", max_output=700) == "yes"
    r, body = seen[0], json.loads(seen[0].content)
    assert (r.method, str(r.url)) == ("POST", "https://api.anthropic.com/v1/messages")
    assert r.headers["x-api-key"] == "anthropic-key" and r.headers["anthropic-version"] == "2026-10-21" and "authorization" not in r.headers
    assert set(body) == {"model", "max_tokens", "system", "messages", "output_config"}
    assert body["model"] == "claude-test" and body["system"] == "system" and body["max_tokens"] > 700
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": Reply.model_json_schema()}}
    assert body["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "question"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(b"png").decode()}}]}]
    assert db.execute("SELECT provider, input_tokens, output_tokens FROM usage_events ORDER BY id DESC LIMIT 1").fetchone() == ("api.anthropic.com", 13, 5)


@pytest.mark.parametrize("stop", ["refusal", "schema_enforcement_failed"])
def test_claude_reply_that_must_not_be_used(make_llm, stop):
    calls = []
    with pytest.raises(LLMError, match="not available"):
        ask(make_llm(lambda r: calls.append(r) or claude(stop=stop), **CLAUDE_ONLY))
    assert len(calls) == 1


@pytest.mark.parametrize("settings, field", [(NO_KEYS | OPENAI, "max_completion_tokens"), (NO_KEYS | GEMINI, "max_tokens"), ({}, "max_tokens")])
def test_name_of_the_output_limit(make_llm, settings, field):
    seen = []
    ask(make_llm(lambda r: seen.append(json.loads(r.content)) or ok(), **settings))
    assert {"max_tokens", "max_completion_tokens"} & set(seen[0]) == {field}


@pytest.mark.parametrize("settings", [{}, CLAUDE_ONLY])
@pytest.mark.parametrize("recovers", [True, False])
def test_reply_that_was_cut_off_gets_double_the_room_once(make_llm, settings, recovers):
    limits = []

    def handler(r):
        limits.append(json.loads(r.content)["max_tokens"])
        cut = len(limits) == 1 or not recovers
        if settings:
            return claude(stop="max_tokens" if cut else "end_turn")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answer": "yes"}'}, "finish_reason": "length" if cut else "stop"}]})

    llm = make_llm(handler, **settings)
    if recovers:
        assert ask(llm) == "yes"
    else:
        with pytest.raises(LLMError):
            ask(llm)
    assert len(limits) == 2 and limits[1] == 2 * limits[0]


# ------------------------------------------------ how long to wait for which service

def test_the_service_that_is_free_first_is_waited_for(make_llm, monkeypatch):
    monkeypatch.setattr(llm_client, "SWITCH_AFTER", 0.2)
    hosts = []

    def handler(r):
        hosts.append(r.url.host)
        if len(hosts) > 2:
            return ok()
        return httpx.Response(429, headers={"retry-after": "3" if r.url.host == "one.test" else "1"})

    started = time.monotonic()
    assert ask(make_llm(handler, **SECOND)) == "yes" and 0.9 < time.monotonic() - started < 2.5
    assert hosts == ["one.test", "two.test", "two.test"]


def test_no_wait_when_no_service_is_free_in_time(make_llm):
    started = time.monotonic()
    with pytest.raises(RateLimited) as error:
        ask(make_llm(lambda r: httpx.Response(429, headers={"retry-after": "40" if r.url.host == "one.test" else "20"}), **SECOND), max_wait=10)
    assert error.value.retry_after == 20 and time.monotonic() - started < 2


def test_second_model_with_the_same_key_does_not_wait_again(make_llm):
    """The pause is shorter than the wait the service asked for, so waiting for it would only be refused again."""
    calls, started = [], time.monotonic()
    with pytest.raises(RateLimited):
        ask(make_llm(lambda r: calls.append(r) or httpx.Response(429, headers={"retry-after": "900"}), llm_fallback_model="backup"))
    assert len(calls) == 1 and time.monotonic() - started < 2
