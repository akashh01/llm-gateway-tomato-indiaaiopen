import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import openai
import pytest
import redis

from tests.conftest import REDIS_URL, USAGE, _serve, sql, trace_of
from tests.test_gateway import user
from tomato.gateway.app import create_app
from tomato.gateway.auth import Authenticator
from tomato.gateway.catalog import MODELS, Usage
from tomato.gateway.errors import ServiceUnavailable
from tomato.shared.teams import hash_key

# 1000 input and 200 output tokens on Luna, at 100 rupees per dollar.
LUNA_COST = (Decimal(1000) * Decimal("0.10") + Decimal(200) * Decimal("0.50")) * 100 / 1_000_000


def ask(client, text="hi", **options):
    return client.chat.completions.with_raw_response.create(
        model="auto", messages=user(text), **options)


def team_of(client):
    return sql("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_key(client.api_key))[0][0]


def counters(client) -> dict:
    store = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    [key] = [k for k in store.keys(f"spend:{team_of(client)}:*") if not k.endswith("holds")]
    return {field: int(value) for field, value in store.hgetall(key).items()}


# --- keys

@pytest.mark.parametrize("header", [None, "Bearer", "Bearer wrong", "Basic abc"])
def test_requests_need_a_valid_key(gateway_url, fake, header):
    reply = httpx.post(f"{gateway_url}/v1/chat/completions", json={"model": "auto"},
                       headers={"Authorization": header} if header else {})
    assert reply.status_code == 401
    assert reply.json()["error"]["code"] == "invalid_api_key"


def test_only_a_hash_of_the_key_is_stored(client):
    everything = str(sql("SELECT * FROM api_keys"))
    assert client.api_key not in everything and hash_key(client.api_key) in everything


# --- requests per minute

def test_requests_per_minute(new_client):
    client = new_client(rpm=3)
    for _ in range(3):
        ask(client)
    with pytest.raises(openai.RateLimitError) as caught:
        ask(client)
    assert caught.value.code == "rate_limit_exceeded"
    assert "3 requests per minute" in caught.value.message
    assert 1 <= int(caught.value.response.headers["retry-after"]) <= 60
    assert trace_of(caught.value.response)["outcome"] == "rate_limit_exceeded"


def test_requests_per_minute_holds_in_parallel(new_client):
    client = new_client(rpm=10)
    assert sum(_succeeds(client, "hi") for _ in range(1)) == 1
    with ThreadPoolExecutor(30) as pool:
        served = sum(pool.map(lambda _: _succeeds(client, "hi"), range(30)))
    assert served == 9


def test_zero_rpm_blocks_everything(new_client):
    with pytest.raises(openai.RateLimitError):
        ask(new_client(rpm=0))


# --- budgets

def _succeeds(client, text) -> bool:
    try:
        ask(client, text)
        return True
    except openai.RateLimitError:
        return False


def test_rupee_budget(new_client):
    client = new_client(budget_inr=float(LUNA_COST * 2))
    assert [_succeeds(client, "hi") for _ in range(4)] == [True, True, False, False]
    with pytest.raises(openai.RateLimitError) as caught:
        ask(client)
    assert caught.value.code == "budget_exceeded"
    assert caught.value.response.headers["x-should-retry"] == "false"


def test_token_budget(new_client):
    client = new_client(budget_tokens=2 * USAGE["total_tokens"])
    assert [_succeeds(client, "hi") for _ in range(4)] == [True, True, False, False]


@pytest.mark.parametrize("limits", [{"budget_inr": 0}, {"budget_tokens": 0}])
def test_zero_budget_blocks_everything(new_client, limits):
    assert not _succeeds(new_client(**limits), "hi")


def test_parallel_requests_cannot_overspend(new_client):
    budget = LUNA_COST * 5
    client = new_client(budget_inr=float(budget))
    with ThreadPoolExecutor(50) as pool:
        served = sum(pool.map(lambda _: _succeeds(client, "a moment"), range(50)))
    spent = Decimal(counters(client)["inr"]) / 1_000_000
    assert served >= 1
    assert spent <= budget + LUNA_COST, f"{served} requests spent {spent} of {budget}"


def test_budgets_are_per_team(new_client):
    broke, other = new_client(budget_inr=0), new_client()
    assert not _succeeds(broke, "hi") and _succeeds(other, "hi")


# --- accounting

@pytest.mark.parametrize("stream", [False, True])
def test_usage_matches_the_provider(client, stream):
    reply = ask(client, stream=stream)
    if stream:
        list(reply.parse())
    counted = counters(client)
    assert counted["tokens"] == USAGE["total_tokens"]
    assert Decimal(counted["inr"]) / 1_000_000 == LUNA_COST
    assert counted["held_inr"] == counted["held_tokens"] == 0

    trace = trace_of(reply)
    assert {name: trace[name] for name in USAGE} == USAGE
    assert trace["cost_inr"] == LUNA_COST
    assert trace["outcome"] == "ok" and not trace["usage_estimated"]
    assert trace["stream"] == stream and trace["latency_ms"] >= trace["first_token_ms"]


def test_failed_requests_cost_nothing(client):
    with pytest.raises(openai.APIStatusError) as caught:
        ask(client, "status:500")
    assert trace_of(caught.value.response)["cost_inr"] == 0
    counted = counters(client)
    assert counted["inr"] == counted["held_inr"] == counted["held_tokens"] == 0


def test_hanging_up_is_still_charged(client):
    reply = ask(client, "endless", stream=True)
    stream = reply.parse()
    next(iter(stream))
    stream.close()
    trace = trace_of(reply)
    assert trace["outcome"] == "disconnected" and trace["usage_estimated"]
    assert trace["cost_inr"] > 0
    assert counters(client)["held_inr"] == 0


def test_stream_usage_is_shown_only_when_asked_for(client):
    quiet = list(ask(client, stream=True).parse())
    assert all(chunk.usage is None and chunk.choices for chunk in quiet)
    asked = list(ask(client, stream=True, stream_options={"include_usage": True}).parse())
    assert asked[-1].usage.total_tokens == USAGE["total_tokens"]


def test_counters_are_rebuilt_if_redis_loses_them(new_client):
    client = new_client(budget_inr=float(LUNA_COST * 2))
    trace_of(ask(client))
    store = redis.Redis.from_url(REDIS_URL)
    store.delete(*store.keys(f"spend:{team_of(client)}:*"))
    assert [_succeeds(client, "hi") for _ in range(2)] == [True, False]


def test_price_calculation():
    luna = MODELS["gpt-6-luna"]
    cached = Usage.from_provider({"prompt_tokens": 1000, "completion_tokens": 0,
                                  "total_tokens": 1000,
                                  "prompt_tokens_details": {"cached_tokens": 400}})
    assert luna.cost_micro_inr(cached, 100) == (600 * 0.10 + 400 * 0.01) * 100
    # Reasoning that a provider counts only in the total is billed as output.
    hidden = Usage.from_provider({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40})
    assert hidden.output == 30
    assert Usage.from_provider({}).total == 0


# --- grader hooks

def test_eval_hooks(gateway_url, fake):
    assert set(httpx.get(f"{gateway_url}/api/eval/providers").json()["providers"]) == {
        "openai", "gemini", "groq"}
    bare = httpx.post(f"{gateway_url}/api/eval/team")
    assert set(bare.json()) == {"api_key"}
    full = httpx.post(f"{gateway_url}/api/eval/team",
                      json={"rpm": 7, "budget_inr": 1.5, "blocked_topics": ["politics"]})
    row = sql("""SELECT k.rpm, t.budget_inr, t.blocked_topics FROM api_keys k
                 JOIN teams t ON t.id = k.team_id WHERE key_hash = $1""",
              hash_key(full.json()["api_key"]))[0]
    assert tuple(row) == (7, Decimal("1.5"), ["politics"])


def test_traces_hold_no_message_content(client):
    trace = trace_of(ask(client, "my number is 9876543210"))
    assert "9876543210" not in json.dumps(dict(trace), default=str)


# --- when a database is down

def test_redis_down_does_not_stop_requests(_servers, new_client, caplog):
    client = new_client(rpm=1)
    broken = _servers.settings.model_copy(update={"redis_url": "redis://127.0.0.1:1/0"})
    url, server, thread = _serve(create_app(broken))
    try:
        client = client.copy(base_url=f"{url}/v1")
        ask(client)
        start = time.monotonic()
        for _ in range(5):
            ask(client)
        assert time.monotonic() - start < 1, "only the first request may wait for Redis"
        assert "LIMITS NOT ENFORCED" in caplog.text
    finally:
        server.should_exit = True
        thread.join(10)


def test_known_keys_survive_a_postgres_outage(client, monkeypatch):
    class Pool:
        down = False

        async def fetchrow(self, *_):
            if self.down:
                raise ConnectionRefusedError
            return {"key_id": 1, "team_id": 2, "team": "t", "policy": "best", "rpm": None,
                    "budget_inr": None, "budget_tokens": None, "blocked_topics": [],
                    "cache_enabled": True, "cache_threshold": 0.9, "cache_ttl_s": 60}

    monkeypatch.setattr("tomato.gateway.auth.CACHE_S", 0)
    pool = Pool()
    auth = Authenticator(pool)

    async def scenario():
        await auth.identify("Bearer known")
        pool.down = True
        assert (await auth.identify("Bearer known")).team == "t"
        with pytest.raises(ServiceUnavailable):
            await auth.identify("Bearer stranger")

    asyncio.run(scenario())
