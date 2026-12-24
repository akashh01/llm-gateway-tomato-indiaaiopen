"""Check the running gateway against the real providers.

    uv run python scripts/live_check.py [http://127.0.0.1:8000]

Makes 4 small calls to every provider that has a key.
"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor

import openai

from tomato.gateway.router import MODELS
from tomato.shared.config import Settings

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
client = openai.OpenAI(base_url=f"{BASE}/v1", api_key="unused-for-now", max_retries=0, timeout=90)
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
                arguments += call.function.arguments or ""
    assert json.loads(arguments) == {"id": 42}, arguments
    assert finish == "tool_calls", finish


def check(provider: str, model: str) -> bool:
    ok = True
    for step in (chat, stream, tools, streamed_tools):
        try:
            step(model)
            print(f"PASS  {provider:7} {step.__name__}")
        except Exception as exc:
            ok = False
            print(f"FAIL  {provider:7} {step.__name__}: {type(exc).__name__}: {exc}")
    return ok


settings = Settings()
targets = {}
for model, provider in MODELS.items():
    if getattr(settings, f"{provider}_api_key").get_secret_value():
        targets.setdefault(provider, model)
    else:
        print(f"SKIP  {provider:7} {model}: no API key")
if not targets:
    sys.exit("No provider keys found in .env")
with ThreadPoolExecutor() as pool:
    results = list(pool.map(lambda item: check(*item), targets.items()))
sys.exit(0 if all(results) else 1)
