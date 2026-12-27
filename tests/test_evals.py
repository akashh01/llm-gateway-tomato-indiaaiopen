import time

import pytest

from tests.conftest import sql
from tests.test_admin_ui import log_in, settings_with_logins  # noqa: F401
from tomato.workers.evals import same_answer

MODELS = ["gemini-3.5-flash-lite", "gpt-6-luna"]


def new_team(client, **fields) -> str:
    return client.post("/admin/teams", json={"name": "e", "budget_inr": 50, **fields}).json()["id"]


def prepare(client, team_id, cases) -> dict:
    prompt = client.post(f"/admin/teams/{team_id}/prompts",
                         json={"name": "p", "template": "v1 {{x}}"}).json()["id"]
    client.post(f"/admin/prompts/{prompt}/versions", json={"template": "v2 {{x}}"})
    dataset = client.post(f"/admin/teams/{team_id}/datasets", json={"name": "d", "cases": cases})
    assert dataset.status_code == 201, dataset.text
    return {"prompt": "p", "versions": [1, 2], "models": MODELS,
            "dataset_id": dataset.json()["id"]}


def finish(client, team_id, body) -> dict:
    reply = client.post(f"/admin/teams/{team_id}/evals", json=body)
    assert reply.status_code == 201, reply.text
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        run = client.get(f"/admin/evals/{reply.json()['id']}").json()
        if run["status"] in ("done", "failed"):
            return run
        time.sleep(0.1)
    raise AssertionError(run)


def test_compares_versions_and_models(log_in, fake):  # noqa: F811
    team = log_in("restaurants")
    team_id = team.get("/admin/teams").json()[0]["id"]
    run = finish(team, team_id, prepare(team, team_id, [
        {"variables": {"x": 1}, "input": "hi", "expected": "Hello from OpenAI."},
        {"variables": {"x": 2}, "input": "status:400@openai", "expected": "hello from gemini"},
    ]))
    assert run["status"] == "done" and len(run["results"]) == 8
    assert {r["messages"][0]["content"] for r in fake.requests} == {"v1 1", "v2 1", "v1 2", "v2 2"}
    summary = {(s["model"], s["version"]): s for s in run["summary"]}
    for version in (1, 2):
        # Gemini answers both, and one is right. OpenAI answers one, which is right.
        gemini, luna = (summary[model, version] for model in MODELS)
        assert (gemini["accuracy"], gemini["failed"]) == (0.5, 0)
        assert (luna["accuracy"], luna["failed"]) == (1, 1)
        assert gemini["cost_inr"] > luna["cost_inr"] > 0 and gemini["latency_ms"] is not None
    assert team.get("/admin/evals").json()[0]["summary"] == run["summary"]
    # It was traced as the team's own, and its key no longer works.
    assert len(team.get("/admin/traces", params={"run_id": run["id"]}).json()) == 8
    keys = team.get(f"/admin/teams/{team_id}/keys").json()
    assert [bool(k["revoked_at"]) for k in keys if k["label"] == "eval runner"] == [True]


def test_stops_when_the_budget_is_used_up(log_in):  # noqa: F811
    admin = log_in("admin")
    team_id = new_team(admin, budget_inr=0)
    run = finish(admin, team_id, prepare(admin, team_id, [
        {"variables": {"x": 1}, "input": "hi", "expected": "x"}]))
    assert run["status"] == "failed" and "budget" in run["error"]


def test_continues_a_run_whose_worker_died(log_in, fake):  # noqa: F811
    admin = log_in("admin")
    team_id = new_team(admin)
    body = prepare(admin, team_id, [{"variables": {"x": 1}, "input": "hi", "expected": "x"}])
    run_id = sql("""INSERT INTO eval_runs (team_id, prompt, versions, models, dataset, cases)
                    SELECT $1, 'p', '{1}', $2, 'd', cases FROM datasets WHERE id = $3
                    RETURNING id""", team_id, MODELS, body["dataset_id"])[0]["id"]
    sql("""INSERT INTO eval_results (run_id, version, model, case_no, answer, correct)
           VALUES ($1, 1, $2, 0, 'kept', false) ON CONFLICT DO NOTHING""", run_id, MODELS[0])
    sql("""UPDATE eval_runs SET status = 'running', heartbeat_at = now() - interval '1 hour'
           WHERE id = $1""", run_id)
    deadline = time.monotonic() + 15
    while admin.get(f"/admin/evals/{run_id}").json()["status"] != "done":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert len(admin.get(f"/admin/evals/{run_id}").json()["results"]) == 2


def test_only_the_teams_own_things_can_be_run(log_in):  # noqa: F811
    admin = log_in("admin")
    one, other = new_team(admin), new_team(admin)
    body = prepare(admin, one, [{"input": "hi", "expected": "x"}])
    assert admin.post(f"/admin/teams/{other}/evals", json=body).status_code == 400  # its prompt
    prepare(admin, other, [{"input": "hi", "expected": "x"}])
    assert admin.post(f"/admin/teams/{other}/evals", json=body).status_code == 409  # its dataset
    unknown = admin.post(f"/admin/teams/{one}/evals", json=body | {"models": ["nope"]})
    assert unknown.status_code == 400


@pytest.mark.parametrize("answer, same", [
    ("approve", True), (" **Approve.**\n", True), ("approve it", False), ("", False)])
def test_same_answer(answer, same):
    assert same_answer(answer, "Approve") is same
