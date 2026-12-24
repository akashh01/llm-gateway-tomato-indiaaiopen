import httpx
import pytest
from fastapi.testclient import TestClient

from tomato.control.app import create_app


@pytest.fixture
def admin(settings, _servers):
    with TestClient(create_app(settings)) as client:
        client.headers["Authorization"] = "Bearer admin-secret"
        yield client


def chat(gateway_url, api_key) -> int:
    return httpx.post(f"{gateway_url}/v1/chat/completions",
                      headers={"Authorization": f"Bearer {api_key}"},
                      json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
                      ).status_code


def test_needs_the_admin_token(admin, settings):
    for header in ("", "Bearer nope"):
        assert admin.get("/admin/teams", headers={"Authorization": header}).status_code == 401
    unset = settings.model_copy(update={"admin_token": type(settings.admin_token)("")})
    with TestClient(create_app(unset)) as client:
        assert client.get("/admin/teams", headers={"Authorization": "Bearer "}).status_code == 503


def test_team_and_key_lifecycle(admin, gateway_url, fake, monkeypatch):
    monkeypatch.setattr("tomato.gateway.auth.CACHE_S", 0)
    team = admin.post("/admin/teams", json={"name": "support", "policy": "fastest"}).json()
    key = admin.post(f"/admin/teams/{team['id']}/keys", json={"rpm": 100}).json()
    assert chat(gateway_url, key["api_key"]) == 200
    assert fake.requests[-1]["model"] == "openai/gpt-oss-20b"

    changed = admin.patch(f"/admin/teams/{team['id']}", json={"policy": "best", "budget_inr": 0})
    assert changed.json()["policy"] == "best" and changed.json()["name"] == "support"
    assert chat(gateway_url, key["api_key"]) == 429
    admin.patch(f"/admin/teams/{team['id']}", json={"budget_inr": None})
    assert chat(gateway_url, key["api_key"]) == 200

    assert key["api_key"] not in admin.get(f"/admin/teams/{team['id']}/keys").text
    admin.patch(f"/admin/keys/{key['id']}", json={"rpm": 0})
    assert chat(gateway_url, key["api_key"]) == 429
    admin.delete(f"/admin/keys/{key['id']}")
    assert chat(gateway_url, key["api_key"]) == 401


@pytest.mark.parametrize("bad", [{"name": ""}, {"name": "x", "policy": "magic"},
                                 {"name": "x", "budget_inr": -1}, {"name": "x", "typo": 1}])
def test_rejects_bad_teams(admin, bad):
    assert admin.post("/admin/teams", json=bad).status_code == 422


def test_unknown_ids(admin):
    missing = "00000000-0000-0000-0000-000000000000"
    assert admin.patch(f"/admin/teams/{missing}", json={"name": "x"}).status_code == 404
    assert admin.post(f"/admin/teams/{missing}/keys", json={}).status_code == 404
    assert admin.delete(f"/admin/keys/{missing}").status_code == 404
