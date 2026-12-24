"""Which provider and model serve a request.

A fixed table for now. Iteration 3 replaces the inside of `choose` with team
policies (cheapest, fastest, best) and fallback.
"""

from tomato.gateway.errors import ErrorKind, ProviderError
from tomato.gateway.providers import Provider

# model -> provider. For unknown names such as "auto", the first model whose
# provider has a key is used.
MODELS = {
    "gpt-6-luna": "openai",
    "gemini-helium": "gemini",
    "gemini-3.5-flash-lite": "gemini",
    "openai/gpt-oss-120b": "groq",
    "openai/gpt-oss-20b": "groq",
}


def choose(model: str, providers: dict[str, Provider]) -> tuple[Provider, str]:
    candidates = [model] if model in MODELS else list(MODELS)
    for name in candidates:
        provider = providers[MODELS[name]]
        if provider.configured:
            return provider, name
    if model in MODELS:
        raise ProviderError(ErrorKind.AUTH, MODELS[model], f"{MODELS[model]} has no API key set")
    raise ProviderError(ErrorKind.AUTH, "none", "no provider has an API key set")
