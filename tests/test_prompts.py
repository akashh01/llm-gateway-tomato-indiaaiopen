"""The prompt registry: filling, versions, promotion, and staying inside one team."""

import httpx
import openai
import pytest

from tests.conftest import trace_of
from tests.test_control import admin  # noqa: F401
from tests.test_gateway import user
from tomato.shared.prompts import fill, variables_of


class Team:
    def __init__(self, admin, gateway_url, **settings):  # noqa: F811
        self.admin = admin
        body = {"name": "prompts", "cache_enabled": False, **settings}
        self.id = admin.post("/admin/teams", json=body).json()["id"]
        key = admin.post(f"/admin/teams/{self.id}/keys", json={}).json()["api_key"]
        self.client = openai.OpenAI(base_url=f"{gateway_url}/v1", api_key=key, max_retries=0)

    def add_prompt(self, template, name="greet"):
        reply = self.admin.post(f"/admin/teams/{self.id}/prompts",
                                json={"name": name, "template": template})
        assert reply.status_code == 201, reply.text
        return reply.json()["id"]

    def ask(self, variables, question="hi", **prompt):
        return self.client.chat.completions.with_raw_response.create(
            model="auto", messages=user(question),
            extra_body={"prompt": {"name": "greet", "variables": variables, **prompt}})


@pytest.fixture
def new_team(admin, gateway_url, fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr("tomato.gateway.prompts.CACHE_S", 0)
    return lambda **settings: Team(admin, gateway_url, **settings)


def test_filling():
    assert variables_of("{{a}} {{ b }} {{a}} {c} {{}}") == ["a", "b"]
    assert fill("{{a}}, {{ b }}!", {"a": "{{b}}", "b": 2}) == "{{b}}, 2!"


def test_promoting_changes_what_the_gateway_sends(new_team, admin, fake):  # noqa: F811
    team = new_team()
    prompt_id = team.add_prompt("Hello {{name}}")
    reply = admin.post(f"/admin/prompts/{prompt_id}/versions", json={"template": "Bye {{name}}"})
    assert reply.json() == {"version": 2}

    def sent(**prompt) -> str:
        raw = team.ask({"name": "Asha"}, **prompt)
        body = fake.requests[-1]
        assert "prompt" not in body and body["messages"][1:] == user("hi")
        assert body["messages"][0]["role"] == "system"
        return f"{body['messages'][0]['content']} ({raw.headers['x-tomato-prompt']})"

    assert sent() == "Hello Asha (greet@1)"
    assert sent(version=2) == "Bye Asha (greet@2)"
    assert admin.post(f"/admin/prompts/{prompt_id}/promote", json={"version": 2}).status_code == 200
    assert sent() == "Bye Asha (greet@2)"
    admin.post(f"/admin/prompts/{prompt_id}/promote", json={"version": 1})
    assert sent() == "Hello Asha (greet@1)"
    assert admin.post(f"/admin/prompts/{prompt_id}/promote", json={"version": 3}).status_code == 404

    versions = admin.get(f"/admin/prompts/{prompt_id}/versions").json()
    assert [(v["version"], v["variables"]) for v in versions] == [(2, ["name"]), (1, ["name"])]
    trace = trace_of(team.ask({"name": "Asha"}))
    assert (trace["prompt"], trace["prompt_version"]) == ("greet", 1)


def test_wrong_use_is_a_clear_400(new_team):
    team, other = new_team(), new_team()
    team.add_prompt("Hello {{name}} from {{city}}")
    for asker, variables, prompt, problem in (
        (team, {"name": "A"}, {}, "needs variables: city"),
        (team, {"name": "A", "city": "B"}, {"version": 9}, "no prompt 'greet' version 9"),
        (other, {"name": "A", "city": "B"}, {}, "no prompt 'greet'"),  # not its prompt
    ):
        with pytest.raises(openai.BadRequestError) as error:
            asker.ask(variables, **prompt)
        assert problem in error.value.message


def test_guardrails_cover_what_is_filled_in(new_team, fake):
    team = new_team(blocked_topics=["politics"])
    team.add_prompt("About {{topic}}")
    with pytest.raises(openai.BadRequestError) as error:
        team.ask({"topic": "politics"})
    assert error.value.code == "blocked_topic" and not fake.requests
    team.ask({"topic": "mail ravi@example.com"})
    assert fake.requests[-1]["messages"][0]["content"] == "About mail [EMAIL_1]"


def test_a_new_version_never_gets_the_old_answers(new_team, admin, fake):  # noqa: F811
    team = new_team(cache_enabled=True)
    prompt_id = team.add_prompt("Same text")
    admin.post(f"/admin/prompts/{prompt_id}/versions", json={"template": "Same text"})
    assert [team.ask({}, version=v).headers["x-tomato-cache"] for v in (1, 1, 2, 2)] == [
        "miss", "hit", "miss", "hit"]


def test_names_are_unique_in_a_team_only(new_team, admin):  # noqa: F811
    team = new_team()
    team.add_prompt("x")
    new_team().add_prompt("x")
    url = f"/admin/teams/{team.id}/prompts"
    assert admin.post(url, json={"name": "greet", "template": "x"}).status_code == 409
    assert admin.post(url, json={"name": "Not OK", "template": "x"}).status_code == 422


def test_fallback_can_be_switched_off(new_team, gateway_url):
    team = new_team()
    reply = httpx.post(f"{gateway_url}/v1/chat/completions", json={
        "model": "gpt-6-luna", "messages": user("status:500@openai")}, headers={
        "Authorization": f"Bearer {team.client.api_key}", "X-Tomato-Fallback": "off"})
    assert reply.status_code == 503


def test_pinned_requests_do_not_open_the_circuit_for_others(new_team, gateway_url, _servers):
    key = new_team().client.api_key

    def ask(text, **headers):
        return httpx.post(f"{gateway_url}/v1/chat/completions", json={
            "model": "gpt-6-luna", "messages": user(text)},
            headers={"Authorization": f"Bearer {key}", **headers})

    breaker = _servers.app.state.chat._executor.breaker
    for _ in range(6):
        ask("status:500@openai", **{"X-Tomato-Fallback": "off"})
    assert not breaker.is_open("gpt-6-luna")
    for _ in range(6):
        ask("status:500@openai")
    assert breaker.is_open("gpt-6-luna")
