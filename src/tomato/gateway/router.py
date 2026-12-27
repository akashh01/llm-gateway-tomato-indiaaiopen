"""Turns the requested model name into an ordered list of models to try."""

from collections.abc import Collection
from dataclasses import dataclass

from tomato.gateway.catalog import MODELS, POLICIES, Model
from tomato.gateway.errors import ServiceUnavailable
from tomato.shared.teams import Policy


@dataclass(frozen=True)
class Plan:
    policy: Policy
    models: list[Model]
    pinned: bool = False  # only this model will do, as in an eval


def plan(requested: str, team_policy: Policy, configured: Collection[str]) -> Plan:
    """`requested` may be a policy name, a model name, or anything else, such as "auto"."""
    policy = requested if requested in POLICIES else team_policy
    names = POLICIES[policy]
    if requested in MODELS:
        names = [requested, *(name for name in names if name != requested)]
    models = [MODELS[name] for name in names if MODELS[name].provider in configured]
    if not models:
        raise ServiceUnavailable("no provider has an API key set")
    return Plan(policy, models)


def failing_providers(chaos_header: str | None) -> set[str]:
    """Reads `X-Tomato-Chaos: fail-provider=<name>`. Several names may be comma separated."""
    key, _, names = (chaos_header or "").partition("=")
    if key.strip().lower() != "fail-provider":
        return set()
    return {name.strip().lower() for name in names.split(",") if name.strip()}
