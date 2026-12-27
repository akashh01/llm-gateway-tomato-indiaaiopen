import json

import httpx
import pytest

from tests.conftest import sql, trace_of
from tests.test_control import admin  # noqa: F401
from tests.test_gateway import TOOLS, user
from tomato.gateway.cache import cache_key, same_details

QUESTION = "What is the capital of France?"
SIMILAR = QUESTION + "~near"  # see conftest._vector


@pytest.fixture
def cached(new_client):
    return new_client(cache=True)


def ask(client, question=QUESTION, model="auto", system=None, **options):
    messages = [{"role": "system", "content": system}] if system else []
    raw = client.chat.completions.with_raw_response.create(
        model=model, messages=messages + user(question), **options)
    reply = raw.parse()
    if options.get("stream"):
        text = "".join(c.choices[0].delta.content or "" for c in reply if c.choices)
    else:
        text = reply.choices[0].message.content
    return raw.headers["x-tomato-cache"], text, raw


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("second", [False, True])
def test_same_question_is_free_and_skips_the_provider(cached, fake, first, second):
    status, text, _ = ask(cached, stream=first)
    assert status == "miss"
    status, again, raw = ask(cached, stream=second)
    assert (status, again) == ("hit", text)
    assert len(fake.requests) == 1 and not fake.small_requests
    trace = trace_of(raw)
    assert (trace["cache"], trace["cache_similarity"]) == ("hit", 1)
    assert trace["cost_inr"] == 0 and trace["total_tokens"] == 0


def test_similar_question_is_confirmed_once(cached, fake):
    ask(cached)
    fake.small_answer = "YES"
    status, _, raw = ask(cached, SIMILAR)
    assert status == "hit" and len(fake.requests) == 1
    trace = trace_of(raw)
    assert trace["cache_similarity"] == pytest.approx(0.95, abs=0.001)
    # The trace shows the question we asked the small model, and what it cost.
    (check,) = json.loads(trace["checks"])
    assert (check["purpose"], check["answer"]) == ("same question", "yes")
    assert check["model"] and check["cost_inr"] == float(trace["cost_inr"]) > 0
    assert ask(cached, SIMILAR)[0] == "hit"
    assert len(fake.small_requests) == 1


@pytest.mark.parametrize("answer", ["NO", "MAYBE", "down"])
def test_not_confirmed_means_miss(cached, fake, answer):
    ask(cached)
    fake.small_answer = answer
    status, _, raw = ask(cached, SIMILAR)
    assert status == "miss" and len(fake.requests) == 2 and fake.small_requests
    (check,) = json.loads(trace_of(raw)["checks"])
    assert check["answer"] == {"NO": "no", "MAYBE": "unclear", "down": "failed"}[answer]


def test_threshold_is_per_team(cached, fake):
    fake.small_answer = "YES"
    ask(cached)
    assert ask(cached, QUESTION + "~far")[0] == "miss"
    assert not fake.small_requests


def test_teams_do_not_share(cached, new_client, fake):
    ask(cached)
    assert ask(new_client(cache=True))[0] == "miss" and len(fake.requests) == 2


def test_anything_else_different_is_a_miss(cached, fake):
    ask(cached)
    for change in ({"system": "Answer in Hindi"}, {"temperature": 0.5}, {"model": "best"},
                   {"max_tokens": 5}, {"user": "someone"}):
        assert ask(cached, **change)[0] == "miss", change


def test_requests_that_never_use_the_cache(cached, new_client, fake):
    for options in ({"tools": TOOLS}, {"n": 2}, {"question": "What is the latest news?"},
                    {"question": "Who is 98765 43210?"},
                    {"extra_headers": {"X-Tomato-Chaos": "fail-provider=openai"}},
                    {"extra_headers": {"Cache-Control": "no-cache"}}):
        assert [ask(cached, **options)[0] for _ in range(2)] == ["bypass"] * 2, options
    off = new_client()
    assert [ask(off)[0] for _ in range(2)] == ["bypass"] * 2


def test_expired_answers_are_not_used(cached, fake):
    ask(cached, "How old is this?")
    sql("""UPDATE cache_entries SET created_at = now() - interval '2 hours'
           WHERE question = 'How old is this?'""")
    assert ask(cached, "How old is this?")[0] == "miss"
    assert ask(cached, "How old is this?")[0] == "hit"


def test_works_without_embeddings(cached, fake):
    fake.embeddings_down = True
    assert ask(cached)[0] == "miss"
    assert ask(cached)[0] == "hit"
    assert ask(cached, SIMILAR)[0] == "miss"
    assert len(fake.embedded) == 1  # paused after the first failure


def test_broken_streams_are_not_cached(cached, fake):
    with pytest.raises(Exception):  # noqa: B017
        ask(cached, "drop", stream=True)
    with pytest.raises(Exception):  # noqa: B017
        ask(cached, "drop", stream=True)
    assert len(fake.requests) == 2


@pytest.mark.parametrize("a,b,same", [
    ("refund for 3 items", "refund for 3 products", True),
    ("refund for 3 items", "refund for 4 items", False),
    ("is 1.5 kg ok", "is 15 kg ok", False),
    ("which foods are vegan", "which foods are not vegan", False),
    ("why does it work", "why doesn\u2019t it work", False),
])
def test_details_must_match(a, b, same):
    assert same_details(a, b) is same


def test_earlier_messages_are_part_of_the_key():
    def key(*texts):
        return cache_key({"model": "auto", "messages": [
            {"role": "user", "content": text} for text in texts]}, "best").context

    assert key("a", "b") == key("a", "c") != key("x", "b")


def test_hit_rate(admin, gateway_url, fake):  # noqa: F811
    team = admin.post("/admin/teams", json={"name": "cachers", "cache_ttl_s": 60}).json()
    key = admin.post(f"/admin/teams/{team['id']}/keys", json={}).json()["api_key"]
    for _ in range(4):
        reply = httpx.post(f"{gateway_url}/v1/chat/completions",
                           headers={"Authorization": f"Bearer {key}"},
                           json={"model": "auto", "messages": user("hi")})
    trace_of(reply)
    rows = {row["team"]: row for row in admin.get("/admin/cache").json()}
    assert rows["cachers"]["hits"] == 3 and rows["cachers"]["misses"] == 1
    assert rows["cachers"]["hit_rate"] == 0.75
