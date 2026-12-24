import json
import time

import openai
import pytest

from tests.conftest import trace_of
from tests.test_gateway import user
from tomato.gateway import router
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.catalog import POLICIES
from tomato.gateway.errors import ServiceUnavailable

ALL = {"openai", "gemini", "groq"}


def ask(client, text="hi", model="auto", chaos=None, **options):
    headers = {"X-Tomato-Chaos": f"fail-provider={chaos}"} if chaos else {}
    return client.chat.completions.with_raw_response.create(
        model=model, messages=user(text), extra_headers=headers, **options)


def names(plan) -> list[str]:
    return [model.name for model in plan.models]


# --- choosing the order

def test_cheapest_order_follows_prices():
    assert POLICIES["cheapest"] == [
        "gpt-6-luna", "openai/gpt-oss-20b", "openai/gpt-oss-120b", "gemini-3.5-flash-lite",
        "gemini-helium"]


@pytest.mark.parametrize("requested", ["auto", "something-new"])
def test_unknown_names_use_the_team_policy(requested):
    assert names(router.plan(requested, "best", ALL)) == POLICIES["best"]


def test_policy_names_override_the_team_policy():
    assert names(router.plan("fastest", "best", ALL)) == POLICIES["fastest"]


def test_named_model_goes_first_then_the_team_policy():
    order = names(router.plan("gemini-helium", "cheapest", ALL))
    assert order[0] == "gemini-helium"
    assert order[1:] == [n for n in POLICIES["cheapest"] if n != "gemini-helium"]


def test_providers_without_a_key_are_left_out():
    assert {m.provider for m in router.plan("gpt-6-luna", "best", {"groq"}).models} == {"groq"}
    with pytest.raises(ServiceUnavailable):
        router.plan("auto", "best", set())


@pytest.mark.parametrize("header,expected", [
    (None, set()), ("", set()), ("nonsense", set()), ("fail-provider=", set()),
    ("fail-provider=openai", {"openai"}), (" Fail-Provider = OpenAI , groq", {"openai", "groq"}),
])
def test_chaos_header(header, expected):
    assert router.failing_providers(header) == expected


def test_each_policy_reaches_its_first_model(client):
    for policy, order in POLICIES.items():
        assert ask(client, model=policy).headers["x-tomato-model"] == order[0]


# --- chaos and fallback

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["auto", "gpt-6-luna", "gemini-helium", "openai/gpt-oss-20b"])
@pytest.mark.parametrize("provider", sorted(ALL))
def test_requests_succeed_when_any_one_provider_fails(client, fake, provider, model, stream):
    reply = ask(client, model=model, chaos=provider, stream=stream)
    if stream:
        assert "नमस्ते" in "".join(
            c.choices[0].delta.content or "" for c in reply.parse())
    else:
        assert reply.parse().choices[0].message.content
    assert reply.headers["x-tomato-provider"] != provider
    assert provider not in {r["provider"] for r in fake.requests}


def test_chaos_on_every_provider_is_a_clear_error(client, fake):
    with pytest.raises(openai.APIStatusError) as caught:
        ask(client, chaos="openai,gemini,groq")
    assert caught.value.status_code == 503
    assert fake.requests == []


def test_chaos_does_not_open_the_circuit_for_others(client):
    for _ in range(8):
        ask(client, chaos="openai")
    assert ask(client).headers["x-tomato-provider"] == "openai"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["status:429", "status:500", "status:503", "status:404",
                                     "status:401", "slow", "empty"])
def test_real_failures_fall_back(client, failure, stream):
    if failure == "empty" and not stream:
        pytest.skip("only a stream can be empty")
    reply = ask(client, f"{failure}@openai", stream=stream)
    assert reply.headers["x-tomato-provider"] == "groq"
    assert reply.headers["x-tomato-fallback"] == "true"


def test_a_brief_failure_is_retried_on_the_same_model(client, fake):
    reply = ask(client, "flaky")
    assert reply.headers["x-tomato-provider"] == "openai"
    assert reply.headers["x-tomato-fallback"] == "false"
    assert len(fake.requests) == 2


@pytest.mark.parametrize("command,calls", [
    ("status:500@openai", 2),
    ("status:429:0.01@openai", 2),  # a short Retry-After is worth waiting for
    ("status:429:30@openai", 1),    # a long one is not
    ("slow@openai", 1),
])
def test_when_to_retry(client, fake, command, calls):
    ask(client, command)
    assert [r["provider"] for r in fake.requests].count("openai") == calls


def test_a_hanging_provider_is_waited_for_once(client, fake):
    reply = ask(client, "slow@groq", model="fastest")
    assert reply.headers["x-tomato-provider"] == "gemini"
    assert [r["provider"] for r in fake.requests] == ["groq", "gemini"]


def test_fallback_is_traced(client):
    trace = trace_of(ask(client, "status:500@openai"))
    assert trace["fallback"] and trace["model"] == "openai/gpt-oss-20b"
    assert [(a["model"], a["result"]) for a in json.loads(trace["attempts"])] == [
        ("gpt-6-luna", "server_error"), ("gpt-6-luna", "server_error"),
        ("openai/gpt-oss-20b", "ok")]


# --- circuit breaker

def test_circuit_opens_then_recovers(client, fake):
    for _ in range(3):  # two attempts each, so the fifth failure is in the third request
        ask(client, "status:500@openai")
    fake.requests.clear()
    assert ask(client).headers["x-tomato-provider"] == "groq"
    assert [r["provider"] for r in fake.requests] == ["groq"], "an open circuit must not be called"

    time.sleep(0.6)  # breaker_open_s is 0.5 here
    assert ask(client).headers["x-tomato-provider"] == "openai"


def test_circuit_states():
    now = 0.0
    breaker = CircuitBreaker(failures=3, open_s=30, clock=lambda: now)
    for _ in range(2):
        breaker.failure("m")
    breaker.success("m")  # only failures in a row count
    for _ in range(2):
        breaker.failure("m")
    assert breaker.allow("m")
    breaker.failure("m")
    assert not breaker.allow("m") and breaker.allow("other")

    now = 29.9
    assert not breaker.allow("m")
    now = 30.0
    assert breaker.allow("m"), "one trial"
    assert not breaker.allow("m"), "but only one"
    breaker.failure("m")
    now = 59.9
    assert not breaker.allow("m"), "a failed trial starts the wait again"
    now = 60.0
    assert breaker.allow("m")
    breaker.abandon("m")  # the caller hung up, so another trial may run
    assert breaker.allow("m")
    breaker.success("m")
    assert breaker.allow("m") and breaker.allow("m")
