"""The one-process server that the free host runs."""

import httpx
import pytest
from pydantic import SecretStr

from tests.conftest import _serve
from tomato.server import create_app


@pytest.fixture(scope="module")
def server(_servers):
    settings = _servers.settings.model_copy(update={"admin_password": SecretStr("admin-pass")})
    url, server, thread = _serve(create_app(settings))
    yield url
    server.should_exit = True
    thread.join(10)
    assert not thread.is_alive()  # the workers must not keep it from stopping


def test_health_needs_no_key(server):
    assert httpx.get(f"{server}/healthz").json() == {"status": "ok"}
    assert httpx.head(f"{server}/healthz").status_code == 200  # what uptime monitors send


def test_gateway_and_control_plane_share_one_address(server, fake):
    key = httpx.post(f"{server}/api/eval/team").json()["api_key"]
    reply = httpx.post(f"{server}/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert reply.status_code == 200

    assert httpx.get(f"{server}/admin/teams").status_code == 401
    with httpx.Client(base_url=server) as browser:
        browser.post("/admin/login", json={"username": "admin", "password": "admin-pass"})
        assert browser.get("/admin/teams").status_code == 200
