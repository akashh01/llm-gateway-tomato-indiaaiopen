"""Logins, the judge's limits, and the numbers behind the dashboard."""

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
        "admin_password": secret("admin-pass"), "judge_password": secret("judge-pass"),
        "ui_dir": tmp_path})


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
            assert reply.json() == {"role": username}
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
    for username, password in (("admin", "judge-pass"), ("nobody", ""), ("admin", "")):
        reply = client.post("/admin/login", json={"username": username, "password": password})
        assert reply.status_code == 401

    reply = client.post("/admin/login", json={"username": "admin", "password": "admin-pass"})
    cookie = reply.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" not in cookie
    assert client.get("/admin/me").json() == {"role": "admin"}
    client.post("/admin/logout")
    assert client.get("/admin/me").status_code == 401


def test_cookie_is_secure_behind_https(log_in):
    reply = log_in().post("/admin/login", headers={"X-Forwarded-Proto": "https"},
                          json={"username": "admin", "password": "admin-pass"})
    assert "secure" in reply.headers["set-cookie"].lower()


def test_judge_cannot_become_admin(log_in):
    client = log_in("judge")
    content, signature = client.cookies[COOKIE].split(".")
    claims = json.loads(base64.urlsafe_b64decode(content)) | {"role": "admin"}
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


def test_judge_can_manage_only_its_own_teams(log_in, new_client):
    admin, judge = log_in("admin"), log_in("judge")
    own = new_team(judge)
    assert own["created_by"] == "judge"
    key = judge.post(f"/admin/teams/{own['id']}/keys", json={"rpm": 5}).json()
    assert judge.patch(f"/admin/teams/{own['id']}", json={"policy": "best"}).status_code == 200
    assert judge.patch(f"/admin/keys/{key['id']}", json={"rpm": 6}).status_code == 200
    assert judge.delete(f"/admin/keys/{key['id']}").status_code == 200

    new_client()  # a team of the graders' tests
    graders = sql("SELECT id FROM teams WHERE created_by = 'eval' LIMIT 1")[0]["id"]
    for team_id in (new_team(admin)["id"], graders):
        key = admin.post(f"/admin/teams/{team_id}/keys", json={}).json()
        assert judge.get(f"/admin/teams/{team_id}/keys").status_code == 200
        for reply in (judge.patch(f"/admin/teams/{team_id}", json={"name": "mine"}),
                      judge.post(f"/admin/teams/{team_id}/keys", json={}),
                      judge.patch(f"/admin/keys/{key['id']}", json={"rpm": 0}),
                      judge.delete(f"/admin/keys/{key['id']}")):
            assert reply.status_code == 403


def test_judge_budget_is_capped(log_in):
    judge = log_in("judge")
    team = new_team(judge, budget_inr=50)
    for budget in (51, None):
        body = {"name": "t", "budget_inr": budget}
        assert judge.post("/admin/teams", json=body).status_code == 403
        assert judge.patch(f"/admin/teams/{team['id']}", json=body).status_code == 403
    assert new_team(log_in("admin"), budget_inr=None)["budget_inr"] is None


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
