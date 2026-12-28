from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Read from environment variables, then from .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"

    # Defaults match docker-compose.yml.
    database_url: str = "postgresql://tomato:tomato@127.0.0.1:5432/tomato"
    # The gateway, control plane and each of the two workers open up to this many connections.
    db_pool_size: int = 10
    redis_url: str = "redis://127.0.0.1:6379/0"

    # Logins for the admin page. An account with an empty password does not exist.
    admin_password: SecretStr = SecretStr("")
    # Logins of the two example teams, which see only their own team. See shared/demo.py.
    support_password: SecretStr = SecretStr("")
    restaurants_password: SecretStr = SecretStr("")
    # For scripts: Authorization: Bearer <token> has the rights of `admin`.
    admin_token: SecretStr = SecretStr("")
    # For AI apps: reads every team's numbers through /mcp, and nothing else. Empty = no /mcp.
    mcp_token: SecretStr = SecretStr("")
    ui_dir: Path = Path("admin-ui/dist")

    # /api/eval/* lets anyone create a team, so it is off unless asked for. Teams it
    # creates without a budget get this one, which limits what a stranger can spend.
    eval_hooks_enabled: bool = False
    eval_default_budget_inr: float = 50.0

    usd_to_inr: float = 90.0

    # Where the eval runner and the refund agent reach the gateway, like any other client.
    gateway_url: str = "http://127.0.0.1:8000"

    # Least time between an eval's calls to one model. Free tiers allow only a few a minute.
    eval_interval_s: float = 4.0

    openai_api_key: SecretStr = SecretStr("")
    openai_base_url: str = "https://api.openai.com/v1"

    gemini_api_key: SecretStr = SecretStr("")
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"

    groq_api_key: SecretStr = SecretStr("")
    groq_base_url: str = "https://api.groq.com/openai/v1"

    embedding_timeout_s: float = 2.0
    # A lookup that takes longer than this counts as a miss.
    cache_timeout_s: float = 4.0

    connect_timeout_s: float = 5.0
    # Longest silence we accept from a provider, not the total length of a reply.
    read_timeout_s: float = 30.0

    retry_backoff_s: float = 0.25
    breaker_failures: int = 5
    breaker_open_s: float = 30.0
