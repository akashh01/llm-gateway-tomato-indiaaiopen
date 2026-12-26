"""Check the running gateway against the real providers.

    uv run python scripts/live_check.py [http://127.0.0.1:8000]

Makes about 5 small calls to every provider that has a key, plus one with that provider
failed on purpose. Needs EVAL_HOOKS_ENABLED=true, to create itself a team.
"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor

import httpx
import openai

from tomato.gateway.catalog import MODELS
from tomato.shared.config import Settings

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
team = httpx.post(f"{BASE}/api/eval/team", json={"budget_inr": 20}, timeout=10)
if team.status_code != 200:
    sys.exit(f"Could not create a team ({team.status_code}). Is EVAL_HOOKS_ENABLED=true?")
client = openai.OpenAI(base_url=f"{BASE}/v1", api_key=team.json()["api_key"],
                       max_retries=0, timeout=90)
TOOLS = [{"type": "function", "function": {
    "name": "get_order", "description": "Look up an order by its number",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}},
                   "required": ["id"]}}}]
QUESTION = [{"role": "user", "content": "What is the status of order 42? Use the tool."}]


def chat(model):
    reply = client.chat.completions.create(
        model=model, temperature=0, max_tokens=500,
        messages=[{"role": "user", "content": "Reply with the single word: tomato"}])
    assert "tomato" in reply.choices[0].message.content.lower()
    assert reply.usage.total_tokens > 0


def stream(model):
    chunks = list(client.chat.completions.create(
        model=model, stream=True, stream_options={"include_usage": True},
        messages=[{"role": "user", "content": "Count from 1 to 20, separated by spaces."}]))
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert "20" in text, text
    assert any(c.usage for c in chunks), "no usage reported"


def tools(model):
    """Call the tool, then send its result back."""
    reply = client.chat.completions.create(model=model, messages=QUESTION, tools=TOOLS)
    message = reply.choices[0].message
    assert reply.choices[0].finish_reason == "tool_calls", reply.choices[0].finish_reason
    call = message.tool_calls[0]
    assert json.loads(call.function.arguments) == {"id": 42}
    final = client.chat.completions.create(model=model, tools=TOOLS, messages=[
        *QUESTION, message.model_dump(exclude_none=True),
        {"role": "tool", "tool_call_id": call.id, "content": '{"status": "delivered"}'}])
    assert "delivered" in final.choices[0].message.content.lower()


def streamed_tools(model):
    arguments, finish = "", None
    for chunk in client.chat.completions.create(
            model=model, messages=QUESTION, tools=TOOLS, stream=True):
        for choice in chunk.choices:
            finish = choice.finish_reason or finish
            for call in choice.delta.tool_calls or []:
                assert call.index is not None, "tool call has no index"
                arguments += call.function.arguments or ""
    assert json.loads(arguments) == {"id": 42}, arguments
    assert finish == "tool_calls", finish


def served_by(model, **options) -> str:
    raw = client.chat.completions.with_raw_response.create(
        model=model, messages=[{"role": "user", "content": "Say hi"}], **options)
    assert raw.parse().choices
    return raw.headers["x-tomato-provider"]


def own_provider(model):
    """The other steps only prove something if fallback did not quietly take over."""
    assert served_by(model) == MODELS[model].provider, "another provider answered"


def chaos(model):
    provider = MODELS[model].provider
    other = served_by(model, extra_headers={"X-Tomato-Chaos": f"fail-provider={provider}"})
    assert other != provider


def check(provider: str, model: str) -> bool:
    ok = True
    steps = [own_provider, chat, stream, tools, streamed_tools]
    if len(targets) > 1:
        steps.append(chaos)
    else:
        print("SKIP  chaos: needs keys for two providers")
    for step in steps:
        try:
            step(model)
            print(f"PASS  {provider:7} {step.__name__}")
        except Exception as exc:
            ok = False
            print(f"FAIL  {provider:7} {step.__name__}: {type(exc).__name__}: {exc}")
    return ok


settings = Settings()
targets = {}
for model, info in MODELS.items():
    provider = info.provider
    if getattr(settings, f"{provider}_api_key").get_secret_value():
        targets.setdefault(provider, model)
    else:
        print(f"SKIP  {provider:7} {model}: no API key")
if not targets:
    sys.exit("No provider keys found in .env")
with ThreadPoolExecutor() as pool:
    results = list(pool.map(lambda item: check(*item), targets.items()))
sys.exit(0 if all(results) else 1)
