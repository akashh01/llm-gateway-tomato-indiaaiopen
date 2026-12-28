"""The graders' contract, then a small load test, against a running gateway.

    uv run python scripts/load_test.py https://tomato-ai-platform-e3sj.onrender.com

Needs EVAL_HOOKS_ENABLED=true there. About 20 requests reach a real model, to spare free quotas.
The 50 parallel streams repeat one cached question, so they measure the gateway, not a provider.
"""

import asyncio
import sys
import time
from statistics import quantiles

import httpx

STREAMS, ROUNDS = 50, 4
TOOLS = [{"type": "function", "function": {
    "name": "get_order", "description": "Look up an order",
    "parameters": {"type": "object", "properties": {"id": {"type": "string"}},
                   "required": ["id"]}}}]
failed = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global failed
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}  {detail}", flush=True)


def spread(times: list[float]) -> str:
    cuts = quantiles(times, n=100, method="inclusive")
    return f"p50 {cuts[49] * 1000:.0f} ms, p95 {cuts[94] * 1000:.0f} ms, " \
           f"max {max(times) * 1000:.0f} ms"


async def new_team(client: httpx.AsyncClient, **options) -> str:
    reply = await client.post("/api/eval/team", json=options)
    reply.raise_for_status()
    return reply.json()["api_key"]


async def ask(client: httpx.AsyncClient, key: str, text: str, chaos: str = "", **extra):
    headers = {"Authorization": f"Bearer {key}"}
    if chaos:
        headers["X-Tomato-Chaos"] = f"fail-provider={chaos}"
    body = {"model": "auto", "messages": [{"role": "user", "content": text}], "max_tokens": 300}
    return await client.post("/v1/chat/completions", headers=headers, json=body | extra)


async def contract(client: httpx.AsyncClient) -> None:
    providers = (await client.get("/api/eval/providers")).json()["providers"]
    check("providers", len(providers) >= 2, providers)
    bare = await client.post("/api/eval/team")
    check("team without a body", bare.is_success and list(bare.json()) == ["api_key"])
    key = bare.json()["api_key"]

    reply = await ask(client, key, "Say hello")
    check("model auto", reply.status_code == 200, reply.headers.get("x-tomato-model"))
    reply = await ask(client, key, "Where is order 17?", tools=TOOLS, tool_choice="required")
    calls = reply.is_success and reply.json()["choices"][0]["message"].get("tool_calls")
    check("tools", bool(calls), reply.status_code)
    reply = await ask(client, key, "Count to five", stream=True)
    check("stream", reply.text.rstrip().endswith("data: [DONE]"), reply.status_code)
    for name in providers:
        reply = await ask(client, key, "Say hello", chaos=name)
        other = reply.headers.get("x-tomato-provider")
        check(f"chaos {name}", reply.status_code == 200 and other != name, f"answered by {other}")
    reply = await ask(client, key, "Say hello", chaos=",".join(providers))
    check("chaos on all is a clean error", reply.status_code in (502, 503), reply.status_code)

    limited = await new_team(client, rpm=1)
    codes = [(await ask(client, limited, "Say hello")).status_code for _ in range(2)]
    check("rpm=1", codes == [200, 429], codes)
    reply = await ask(client, await new_team(client, budget_inr=0), "Say hello")
    check("budget_inr=0", reply.status_code == 429, reply.status_code)
    reply = await ask(client, await new_team(client, blocked_topics=["politics"]),
                      "Let us talk politics")
    check("blocked_topics", reply.status_code == 400, reply.json()["error"]["code"])
    reply = await ask(client, "wrong", "Say hello")
    check("wrong key", reply.status_code == 401, reply.status_code)


async def one_stream(client: httpx.AsyncClient, key: str, text: str) -> tuple[bool, float, float]:
    """Whether it was a complete cached stream, time to first byte, and total time."""
    started = time.perf_counter()
    first, seen = 0.0, ""
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": text}]}
    try:
        async with client.stream("POST", "/v1/chat/completions", json=body,
                                 headers={"Authorization": f"Bearer {key}"}) as reply:
            async for part in reply.aiter_text():
                first = first or time.perf_counter() - started
                seen += part
            ok = reply.headers.get("x-tomato-cache") == "hit" and "[DONE]" in seen
    except httpx.HTTPError:
        ok = False
    return ok, first, time.perf_counter() - started


async def load(client: httpx.AsyncClient) -> None:
    async def timed_ping() -> float:
        started = time.perf_counter()
        (await client.get("/healthz")).raise_for_status()
        return time.perf_counter() - started

    await asyncio.gather(*(timed_ping() for _ in range(STREAMS)))  # opens the connections
    pings = await asyncio.gather(*(timed_ping() for _ in range(STREAMS)))
    print(f"\n{STREAMS} pings at once (network and server only): {spread(pings)}")

    key, question = await new_team(client), "Why do onions make people cry?"
    await ask(client, key, question)  # not the same settings, so the next one fills the cache
    await one_stream(client, key, question)
    alone = [await one_stream(client, key, question) for _ in range(10)]
    print(f"one stream at a time: first byte {spread([r[1] for r in alone])}")
    results, started = [], time.perf_counter()
    for _ in range(ROUNDS):
        results += await asyncio.gather(
            *(one_stream(client, key, question) for _ in range(STREAMS)))
    took = time.perf_counter() - started
    good = [r for r in results if r[0]]
    check(f"{STREAMS} streams at once, {ROUNDS} times", len(good) == len(results),
          f"{len(good)}/{len(results)} complete, {len(results) / took:.0f} a second")
    print(f"     first byte: {spread([r[1] for r in results])}")
    print(f"     whole:      {spread([r[2] for r in results])}")

    async def real(n: int) -> tuple[int, float, str]:
        started = time.perf_counter()
        reply = await ask(client, key, f"What is {n} times 7? Only the number.")
        return (reply.status_code, time.perf_counter() - started,
                reply.headers.get("x-tomato-provider", "none"))

    replies = await asyncio.gather(*(real(n) for n in range(11, 21)))
    check("10 real model requests at once", all(r[0] == 200 for r in replies),
          f"{sorted(r[2] for r in replies)}, {spread([r[1] for r in replies])}")


async def main(url: str) -> int:
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=url, timeout=90, limits=limits) as client:
        await contract(client)
        await load(client)
    print(f"\n{failed} failed" if failed else "\nall passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")))
