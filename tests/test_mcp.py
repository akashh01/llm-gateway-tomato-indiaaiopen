"""The MCP server, asked by the official client over a real connection."""

import asyncio
import json
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from tests.conftest import _serve, sql
from tomato.control import mcp
from tomato.control.app import create_app
from tomato.control.mcp import INDIA, period_bounds

TOKEN = "read-only-secret"
PING = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def server(_servers):
    settings = _servers.settings.model_copy(update={"mcp_token": SecretStr(TOKEN)})
    url, server, thread = _serve(create_app(settings))
    yield url
    server.should_exit = True
    thread.join(10)
    assert not thread.is_alive()


def use(url: str, work):
    async def run():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
            async with Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
                return await work(client)

    return asyncio.run(run())


def call(url: str, tool: str, **arguments) -> dict:
    result = use(url, lambda client: client.call_tool(tool, arguments))
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def new_team(name: str, created_by: str = "admin", budget: float | None = None) -> str:
    [row] = sql("INSERT INTO teams (name, created_by, budget_inr) VALUES ($1, $2, $3::float8) "
                "RETURNING id", name, created_by, budget)
    return str(row["id"])


def add_trace(team_id: str, when: datetime, cost: float = 0, status: int = 200,
              outcome: str = "ok", attempts=(), model: str | None = "test-model") -> None:
    sql("""INSERT INTO traces (request_id, created_at, month, team_id, key_id, requested_model,
               policy, provider, model, stream, status, outcome, fallback, attempts,
               prompt_tokens, completion_tokens, total_tokens, cost_inr, usage_estimated,
               latency_ms)
           VALUES ($1, $2, $3, $4, $4, 'auto', 'cheapest', 'groq', $5, false, $6, $7, false,
                   $8::text::jsonb, 10, 5, 15, $9::float8, false, 100)""",
        uuid4().hex, when, when.astimezone(INDIA).strftime("%Y-%m"), team_id, model, status,
        outcome, json.dumps(list(attempts)), cost)


def just_now() -> datetime:
    return datetime.now(INDIA) - timedelta(seconds=1)


def test_only_the_token_opens_it(server):
    def status(**headers) -> int:
        return httpx.post(f"{server}/mcp", json=PING, headers=HEADERS | headers).status_code

    assert status() == 401
    for wrong in ("Bearer nope", "Bearer", "Bearer admin-secret", TOKEN, "Bearer नमस्ते".encode()):
        assert status(Authorization=wrong) == 401
    right = {"Authorization": f"Bearer {TOKEN}"}
    assert status(**right) == 200
    # The live site's name must work, and other websites' scripts must not.
    assert status(**right, Host="tomato-ai-platform-e3sj.onrender.com") == 200
    assert status(**right, Origin="https://evil.example") == 403


def test_the_token_opens_nothing_else(server):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert httpx.get(f"{server}/admin/teams", headers=headers).status_code == 401


def test_off_without_a_token(_servers):
    url, app, thread = _serve(create_app(_servers.settings))
    for header in ("Bearer", f"Bearer {TOKEN}"):
        reply = httpx.post(f"{url}/mcp", json=PING, headers=HEADERS | {"Authorization": header})
        assert reply.status_code in (404, 405)
    app.should_exit = True
    thread.join(10)


def test_tools_say_they_only_read(server):
    tools = use(server, lambda client: client.list_tools()).tools
    assert {tool.name for tool in tools} == {
        "team_usage", "budget_status", "model_usage", "recent_problems"}
    assert all(tool.annotations.read_only_hint and tool.description for tool in tools)


def test_which_team_spent_the_most_yesterday(server):
    today = datetime.now(INDIA).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    first, second, tests = new_team("Big"), new_team("Small"), new_team("eval", "eval")
    add_trace(first, yesterday, 7000)  # midnight belongs to the day it starts
    add_trace(second, today - timedelta(seconds=1), 5000)
    add_trace(second, today, 90_000)  # today, so it must not count
    add_trace(first, yesterday - timedelta(seconds=1), 90_000)  # the day before
    add_trace(tests, yesterday, 80_000)

    answer = call(server, "team_usage", period="yesterday")
    assert [(t["team"], t["cost_inr"]) for t in answer["teams"][:2]] == [
        ("Big", 7000), ("Small", 5000)]
    assert answer["teams"][0]["team_id"] == first
    assert answer["from"] == yesterday.isoformat() and answer["to"] == today.isoformat()
    assert answer["total"]["cost_inr"] == pytest.approx(12_000)
    assert answer["test_teams_left_out"] == {"teams": 1, "requests": 1, "cost_inr": 80_000}

    everyone = call(server, "team_usage", period="yesterday", include_test_teams=True)
    assert everyone["teams"][0]["team"] == "eval" and "test_teams_left_out" not in everyone


def test_says_so_when_nothing_happened(server):
    sql("DELETE FROM traces")
    for tool, rows in (("team_usage", "teams"), ("model_usage", "models")):
        answer = call(server, tool, period="last_month")
        assert answer[rows] == [] and "no requests" in answer["note"]


def test_says_so_when_only_test_teams_were_active(server):
    sql("DELETE FROM traces")
    add_trace(new_team("eval", "eval"), just_now(), 1)
    for tool, rows in (("team_usage", "teams"), ("model_usage", "models")):
        answer = call(server, tool, period="last_hour")
        assert answer[rows] == [] and "Only test teams" in answer["note"]
        everyone = call(server, tool, period="last_hour", include_test_teams=True)
        assert len(everyone[rows]) == 1 and "note" not in everyone


def test_long_lists_are_cut_but_the_total_is_not(server):
    for n in range(22):
        add_trace(new_team(f"many {n}"), just_now(), 1)
    answer = call(server, "team_usage", period="last_hour")
    assert len(answer["teams"]) == 20 and answer["total"]["teams"] >= 22


def test_budget_status_puts_the_closest_first(server):
    over, half, none = new_team("over", budget=10), new_team("half", budget=10), new_team("none")
    zero = new_team("zero", budget=0)
    for team, cost in ((over, 12), (half, 5), (none, 50)):
        add_trace(team, just_now(), cost)
    answer = call(server, "budget_status")
    used = {t["team_id"]: t["used_percent"] for t in answer["teams"]}
    assert used[over] == 120 and used[half] == 50 and used[zero] == 100 and none not in used
    assert list(used.values()) == sorted(used.values(), reverse=True)
    assert answer["teams_without_a_budget"] >= 1


def test_model_usage(server):
    model = f"model-{uuid4().hex[:6]}"
    team = new_team("models")
    add_trace(team, just_now(), 200_000, model=model)
    add_trace(team, just_now(), 1, model=model)
    top = call(server, "model_usage")["models"][0]
    assert (top["model"], top["requests"], top["cost_inr"]) == (model, 2, 200_001)


def test_recent_problems_say_why(server):
    team = new_team("troubled")
    tried = [{"provider": "groq", "model": "m1", "result": "rate_limited"},
             {"provider": "gemini", "model": "m2", "result": "ok"}]
    add_trace(team, just_now(), attempts=tried)  # answered in the end
    add_trace(team, just_now(), status=503, outcome="mcp_test_failed", model=None)
    add_trace(team, just_now(), status=429, outcome="mcp_test_refused", model=None)
    answer = call(server, "recent_problems")
    reasons = {row["reason"]: row for row in answer["requests"]}
    assert reasons["mcp_test_failed"]["kind"] == "failed"
    assert reasons["mcp_test_refused"]["kind"] == "refused"
    assert reasons["mcp_test_failed"]["teams"] == ["troubled"]
    assert any(m["model"] == "m1" and m["reason"] == "rate_limited"
               for m in answer["model_failures"])
    assert not any(m["model"] == "m2" for m in answer["model_failures"])


def test_bad_arguments_and_lost_databases_are_explained(server, monkeypatch):
    wrong = use(server, lambda client: client.call_tool("team_usage", {"period": "1; DROP"}))
    assert wrong.is_error

    monkeypatch.setattr("tomato.control.mcp._FROM", "FROM no_such_table r")
    lost = use(server, lambda client: client.call_tool("team_usage", {}))
    assert lost.is_error and "not available right now" in lost.content[0].text
    assert "no_such_table" not in lost.content[0].text


def test_the_database_refuses_changes(server, monkeypatch, caplog):
    """Even if a tool's query tried to write. nextval() is a write inside a SELECT."""
    add_trace(new_team("still here"), just_now(), 1)
    shown = f"nextval('cache_entries_id_seq') > 0 AND {mcp._SHOWN}"
    monkeypatch.setattr(mcp, "_SHOWN", shown)
    assert use(server, lambda client: client.call_tool("team_usage", {})).is_error
    assert "ReadOnlySQLTransactionError" in caplog.text


@pytest.mark.parametrize("period, start, end", [
    ("yesterday", "2027-02-28T00:00", "2027-03-01T00:00"),
    ("last_7_days", "2027-02-23T00:00", "2027-03-01T00:30"),
    ("this_month", "2027-03-01T00:00", "2027-03-01T00:30"),
    ("last_month", "2027-02-01T00:00", "2027-03-01T00:00"),
])
def test_periods_are_indian_days(period, start, end):
    now = datetime.fromisoformat("2027-02-28T19:00+00:00")  # already 1 March in India
    assert period_bounds(period, now) == tuple(
        datetime.fromisoformat(f"{day}+05:30") for day in (start, end))
