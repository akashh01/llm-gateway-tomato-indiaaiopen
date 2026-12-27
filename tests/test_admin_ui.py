"""Logins, what a team's login can reach, and the numbers behind the dashboard."""

import base64
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sql
from tomato.control.app import create_app
from tomato.control.auth import COOKIE


@pytest.fixture
def settings_with_logins(settings, tmp_path):
    (tmp_path / "index.html").write_text("<title>UI</title>")
    secret = type(settings.admin_token)
    return settings.model_copy(update={
        "admin_password": secret("admin-pass"), "support_password": secret("support-pass"),
        "restaurants_password": secret("restaurants-pass"), "ui_dir": tmp_path})


@pytest.fixture
def log_in(settings_with_logins, _servers):
    clients = []

    def start(username=None, password=None) -> TestClient:
        client = TestClient(create_app(settings_with_logins))
        client.__enter__()
        clients.append(client)
        if username:
            reply = client.post("/admin/login", json={
                "username": username, "password": password or f"{username}-pass"})
            assert reply.json() == {"username": username, "is_admin": username == "admin"}
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def new_team(client, **fields) -> dict:
    reply = client.post("/admin/teams", json={"name": "t", "budget_inr": 10, **fields})
    assert reply.status_code == 201, reply.text
    return reply.json()


def test_login_and_logout(log_in):
    client = log_in()
    for path in ("/me", "/teams", "/stats", "/traces", "/cache"):
        assert client.get(f"/admin{path}").status_code == 401, path
    for username, password in (("admin", "support-pass"), ("nobody", ""), ("admin", "")):
        reply = client.post("/admin/login", json={"username": username, "password": password})
        assert reply.status_code == 401

    reply = client.post("/admin/login", json={"username": "admin", "password": "admin-pass"})
    cookie = reply.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" not in cookie
    assert client.get("/admin/me").json() == {"username": "admin", "is_admin": True}
    client.post("/admin/logout")
    assert client.get("/admin/me").status_code == 401


def test_cookie_is_secure_behind_https(log_in):
    reply = log_in().post("/admin/login", headers={"X-Forwarded-Proto": "https"},
                          json={"username": "admin", "password": "admin-pass"})
    assert "secure" in reply.headers["set-cookie"].lower()


def test_a_team_cannot_become_admin(log_in):
    client = log_in("support")
    content, signature = client.cookies[COOKIE].split(".")
    claims = json.loads(base64.urlsafe_b64decode(content)) | {"user": "admin"}
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    for session in (f"{forged}.{signature}", f"{forged}.", "x", "x.y", "é.é"):
        client.cookies.clear()
        header = {"Cookie": f"{COOKIE}={session}".encode()}
        assert client.get("/admin/me", headers=header).status_code == 401


def test_sessions_expire(log_in, monkeypatch):
    monkeypatch.setattr("tomato.control.auth.SESSION_S", -1)
    client = log_in()
    reply = client.post("/admin/login", json={"username": "admin", "password": "admin-pass"})
    session = reply.headers["set-cookie"].split(";")[0]
    assert client.get("/admin/me", headers={"Cookie": session}).status_code == 401


def test_guessing_is_slowed_down(log_in):
    client = log_in()
    guess = {"username": "admin", "password": "wrong"}
    codes = [client.post("/admin/login", json=guess).status_code for _ in range(11)]
    assert codes == [401] * 10 + [429]


def test_accounts_without_a_password_do_not_exist(settings, _servers):
    with TestClient(create_app(settings)) as client:  # has only ADMIN_TOKEN
        reply = client.post("/admin/login", json={"username": "admin", "password": ""})
        assert reply.status_code == 401


def own_team(client) -> str:
    (team,) = client.get("/admin/teams").json()
    return team["id"]


def test_a_team_login_sees_only_its_own_team(log_in):
    admin, support, restaurants = log_in("admin"), log_in("support"), log_in("restaurants")
    ours, theirs = own_team(restaurants), own_team(support)
    assert ours != theirs and len(admin.get("/admin/teams").json()) >= 2
    trace = add_trace(uuid.UUID(theirs), run_id="secret-run")

    # Lists hold nothing of the other team, even when asked for it by id.
    for path in ("prompts", "datasets", "evals", "traces", f"traces?team_id={theirs}",
                 "traces?run_id=secret-run", "stats", "cache", "teams?search=support"):
        assert admin.get(f"/admin/{path}").status_code == 200
        assert theirs not in restaurants.get(f"/admin/{path}").text, path
    assert trace in [t["request_id"] for t in support.get("/admin/traces").json()]
    seen = support.get("/admin/stats").json()
    assert [t["team_id"] for t in seen["teams"]] == [theirs]
    assert seen["total"]["requests"] == seen["teams"][0]["requests"]

    # And its ids answer as if they did not exist, whatever one tries.
    key = support.post(f"/admin/teams/{theirs}/keys", json={}).json()["id"]
    prompt = support.get("/admin/prompts").json()[0]["id"]
    dataset = support.get("/admin/datasets").json()[0]["id"]
    run = {"prompt": "p", "versions": [1], "models": ["m"], "dataset_id": dataset}
    cases = [{"input": "a", "expected": "b"}]
    for method, path, body in (
        ("GET", f"teams/{theirs}/usage", None), ("GET", f"teams/{theirs}/keys", None),
        ("POST", f"teams/{theirs}/keys", {}), ("PATCH", f"keys/{key}", {"rpm": 0}),
        ("DELETE", f"keys/{key}", None), ("GET", f"prompts/{prompt}/versions", None),
        ("POST", f"teams/{theirs}/prompts", {"name": "x", "template": "x"}),
        ("POST", f"prompts/{prompt}/versions", {"template": "x"}),
        ("POST", f"prompts/{prompt}/promote", {"version": 1}),
        ("POST", f"teams/{theirs}/datasets", {"name": "x", "cases": cases}),
        ("PUT", f"datasets/{dataset}", {"cases": cases}), ("POST", f"teams/{theirs}/evals", run),
    ):
        reply = restaurants.request(method, f"/admin/{path}", json=body)
        assert reply.status_code == 404, (method, path)
    for path in ("orders", "chat", "orders/reset"):
        method = "GET" if path == "orders" else "POST"
        body = {"customer": "Asha", "message": "hi"}
        assert restaurants.request(method, f"/admin/agent/{path}", json=body).status_code == 403


def test_a_team_manages_its_keys_but_not_its_limits(log_in):
    support = log_in("support")
    team_id = own_team(support)
    assert support.patch(f"/admin/teams/{team_id}", json={"budget_inr": 9999}).status_code == 403
    assert support.post("/admin/teams", json={"name": "t"}).status_code == 403

    key = support.post(f"/admin/teams/{team_id}/keys", json={"rpm": 5}).json()["id"]
    assert support.patch(f"/admin/keys/{key}", json={"rpm": 6}).status_code == 200
    assert support.delete(f"/admin/keys/{key}").status_code == 200

    # Revoking the refund agent's own key would break the demo for everybody.
    keys = support.get(f"/admin/teams/{team_id}/keys").json()
    agents = next(k["id"] for k in keys if k["label"] == "refund agent")
    assert support.delete(f"/admin/keys/{agents}").status_code == 403
    assert support.patch(f"/admin/keys/{agents}", json={"rpm": 0}).status_code == 403


def test_example_teams_are_made_once(log_in):
    first, second = log_in("support"), log_in("support")
    assert own_team(first) == own_team(second)
    assert {p["name"] for p in second.get("/admin/prompts").json()} >= {
        "refund-agent", "refund-decision"}


def add_trace(team_id, **changes) -> str:
    trace = {
        "request_id": uuid.uuid4().hex, "team_id": team_id, "key_id": uuid.uuid4(),
        "requested_model": "auto", "policy": "best", "stream": False, "status": 200,
        "outcome": "ok", "fallback": False, "attempts": "[]", "prompt_tokens": 1,
        "completion_tokens": 1, "total_tokens": 2, "cost_inr": 1, "usage_estimated": False,
        "latency_ms": 100, "cache": "miss", **changes}
    places = ", ".join(f"${i}" for i in range(1, len(trace) + 1))
    sql(f"""INSERT INTO traces (created_at, month, {", ".join(trace)}) VALUES
            (now(), to_char(now() AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM'), {places})""",
        *trace.values())
    return trace["request_id"]


def test_dashboard_numbers(log_in):
    admin = log_in("admin")
    name = f"stats {uuid.uuid4()}"
    team_id = uuid.UUID(new_team(admin, name=name)["id"])
    for latency in range(100, 2100, 100):  # 20 successes: 100, 200, ... 2000 ms
        add_trace(team_id, latency_ms=latency)
    add_trace(team_id, latency_ms=1, cache="hit", cost_inr=0)
    add_trace(team_id, latency_ms=9999, status=503, outcome="all_models_failed", cost_inr=0)
    broken = add_trace(team_id, latency_ms=9999, outcome="stream_timeout", fallback=True)
    refused = add_trace(team_id, latency_ms=9999, status=429, outcome="budget_exceeded",
                        cost_inr=0, cache="bypass")

    row = next(t for t in admin.get("/admin/stats").json()["teams"] if t["team"] == name)
    assert (row["requests"], row["errors"], row["refused"], row["fallbacks"]) == (24, 2, 1, 1)
    assert row["error_rate"] == pytest.approx(2 / 23)
    assert row["p50_ms"] == pytest.approx(1050) and row["p95_ms"] == pytest.approx(1905)
    assert row["cost_inr"] == 21 and row["cache_hits"] == 1
    assert admin.get("/admin/stats").json()["total"]["requests"] >= 24
    assert float(admin.get("/admin/teams", params={"search": name}).json()[0]["spent_inr"]) == 21

    def ids(**params) -> list[str]:
        reply = admin.get("/admin/traces", params={"team_id": str(team_id), **params})
        return [trace["request_id"] for trace in reply.json()]

    assert ids(show="refused") == [refused] and ids(show="fallbacks") == [broken]
    assert len(ids(show="errors")) == 2 and len(ids(show="cache_hits")) == 1

    seen, last = [], {}
    while page := admin.get("/admin/traces", params={
            "team_id": str(team_id), "limit": 7, **last}).json():
        seen += [trace["request_id"] for trace in page]
        last = {"before": page[-1]["created_at"], "before_id": page[-1]["request_id"]}
    assert len(seen) == len(set(seen)) == 24


@pytest.mark.parametrize("hours, bars", [(1, 13), (24, 25), (168, 29), (720, 31)])
def test_charts_cover_the_whole_period(log_in, hours, bars):
    admin = log_in("admin")
    team_id = uuid.UUID(new_team(admin)["id"])

    def totals() -> dict:
        reply = admin.get("/admin/stats", params={"hours": hours}).json()
        assert len(reply["timeline"]) in (bars, bars - 1)  # an extra one if both ends are cut off
        added = {name: sum(bar[name] for bar in reply["timeline"])
                 for name in ("answered", "cache_hits", "refused", "errors", "cost_inr")}
        # Every request is in exactly one part of one bar.
        assert reply["total"]["requests"] == sum(
            number for name, number in added.items() if name != "cost_inr")
        return added | {"model": sum(m["requests"] for m in reply["models"]
                                     if m["model"] == "chart-model")}

    before = totals()
    add_trace(team_id, provider="p", model="chart-model")
    add_trace(team_id, cache="hit", cost_inr=0)
    add_trace(team_id, status=429, outcome="budget_exceeded", cost_inr=0)
    add_trace(team_id, outcome="stream_timeout")
    after = totals()
    assert {name: round(after[name] - before[name], 6) for name in after} == {
        "answered": 1, "cache_hits": 1, "refused": 1, "errors": 1, "cost_inr": 2, "model": 1}


def test_a_team_that_was_only_refused_has_no_error_rate(log_in):
    admin = log_in("admin")
    team_id = uuid.UUID(new_team(admin)["id"])
    add_trace(team_id, status=429, outcome="rate_limit_exceeded", cost_inr=0)
    row = next(t for t in admin.get("/admin/stats").json()["teams"]
               if t["team_id"] == str(team_id))
    assert row["error_rate"] is None and row["p50_ms"] is None


def test_search_is_plain_text(log_in):
    admin = log_in("admin")
    new_team(admin, name="100% Sure_thing")
    assert admin.get("/admin/teams", params={"search": "0% sure_"}).json()
    assert not admin.get("/admin/teams", params={"search": "100_"}).json()


def test_serves_the_ui(log_in):
    reply = log_in().get("/")
    assert "<title>UI</title>" in reply.text
    assert "frame-ancestors 'none'" in reply.headers["content-security-policy"]
