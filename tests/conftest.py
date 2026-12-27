"""Tests run the real gateway over real sockets, with real Postgres and Redis.

Only the LLM providers are fake. Start the databases first: docker compose up -d
"""

import asyncio
import json
import os
import threading
import time
from types import SimpleNamespace

import asyncpg
import httpx
import openai
import pytest
import redis
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.gateway.app import create_app
from tomato.shared.config import Settings
from tomato.shared.teams import hash_key
from tomato.workers import evals as eval_worker
from tomato.workers import traces as trace_worker

CHUNK_GAP_S = 0.05
USAGE = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}

# Test files run in parallel processes, so each process gets databases of its own.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
_POSTGRES = "postgresql://tomato:tomato@127.0.0.1:5432/"
DATABASE = f"tomato_test_{_WORKER}"
REDIS_URL = f"redis://127.0.0.1:6379/{15 - int(_WORKER.removeprefix('gw')) % 8}"


def _reply(message: dict, finish: str = "stop") -> dict:
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "fake",
        "choices": [{"index": 0, "message": {"role": "assistant", **message},
                     "finish_reason": finish}],
        "usage": USAGE,
    }


def _chunk(delta: dict, finish: str | None = None) -> str:
    data = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "fake",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _call(arguments: str) -> dict:
    return {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}


def _vector(text: str) -> list[float]:
    """Unit vectors. Adding "~near" or "~far" to a text makes one with that similarity to it."""
    base, _, similarity = text.partition("~")
    first = sum(base.encode()) % 700
    vector = [0.0] * 768
    vector[first] = {"": 1.0, "near": 0.95, "far": 0.7}[similarity]
    vector[first + 1] = (1 - vector[first] ** 2) ** 0.5
    return vector


class FakeProvider:
    """The last user message picks the behaviour, e.g. "status:500".

    "status:500@openai,groq" limits it to those providers; the others answer normally.
    """

    def __init__(self):
        self.requests: list[dict] = []
        self.small_requests: list[dict] = []  # the gateway's own yes/no questions
        self.small_answer = "NO"
        self.embedded: list[str] = []
        self.embeddings_down = False
        self.answers: list[str | dict] = []  # what to say next: a text, or a whole message
        self.closed_early = threading.Event()
        self.app = FastAPI()
        self.app.post("/{provider}/chat/completions")(self.handle)
        self.app.post("/{provider}/embeddings")(self.embed)

    async def embed(self, request: Request):
        body = await request.json()
        self.embedded.append(body["input"])
        if self.embeddings_down:
            return JSONResponse({}, 500)
        return {"data": [{"embedding": _vector(body["input"])}]}

    async def handle(self, provider: str, request: Request):
        body = await request.json()
        if "Answer with one word: YES or NO." in str(body["messages"][0]["content"]):
            self.small_requests.append(body)
            if self.small_answer == "down":
                return JSONResponse({}, 500)
            return _reply({"content": self.small_answer})
        self.requests.append({"provider": provider, "auth": request.headers["authorization"],
                              **body})
        command, _, only = str(body["messages"][-1]["content"]).partition("@")
        if only and provider not in only.split(","):
            command = "hi"
        if command == "flaky" and len(self.requests) == 1:
            command = "status:500"
        if command.startswith("status:"):
            error = {"error": {"message": "upstream says no"}}
            _, status, *retry_after = command.split(":")
            headers = {"retry-after": retry_after[0]} if retry_after else {}
            return JSONResponse(error, status_code=int(status), headers=headers)
        if command == "gemini bad key":
            return JSONResponse([{"error": {"message": "API key not valid: AIza-secret"}}], 400)
        if command == "slow":
            await asyncio.sleep(3)
        if command == "a moment":
            await asyncio.sleep(0.2)
        if body.get("stream"):
            return StreamingResponse(self.stream(provider, command, body),
                                     media_type="text/event-stream")
        if self.answers and isinstance(self.answers[0], dict):
            return _reply(self.answers.pop(0))
        if body.get("tools"):
            call = {"id": "call_1", "type": "function",
                    "function": {"name": "get_order", "arguments": '{"id": 42}'}}
            return _reply({"content": None, "tool_calls": [call]}, "tool_calls")
        return _reply({"content": self.answers.pop(0) if self.answers
                       else f"hello from {provider}"})

    async def stream(self, provider: str, command: str, body: dict):
        if command == "empty":
            yield "data: [DONE]\n\n"
            return
        if body.get("tools") and provider == "gemini":  # as the real one does, 2026-12-26
            for i, order in enumerate((42, 7)):
                yield _chunk({"role": "assistant", "tool_calls": [{
                    "id": f"call_{i}", "type": "function",
                    "function": {"name": "get_order", "arguments": f'{{"id": {order}}}'}}]})
            yield _chunk({"role": "assistant"}, "stop")
            yield "data: [DONE]\n\n"
            return
        if body.get("tools"):
            yield _chunk({"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "get_order", "arguments": ""}}]})
            yield _chunk(_call('{"id"'))
            yield _chunk(_call(": 42}"))
            yield _chunk({}, "tool_calls")
            yield "data: [DONE]\n\n"
            return
        try:
            for i in range(100 if command == "endless" else 4):
                yield _chunk({"content": f"नमस्ते\u2028{i} "})
                await asyncio.sleep(CHUNK_GAP_S)
                if command == "drop":
                    return
        except asyncio.CancelledError:
            self.closed_early.set()
            raise
        yield _chunk({}, "stop")
        if (body.get("stream_options") or {}).get("include_usage"):
            usage = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1,
                     "model": "fake", "choices": [], "usage": USAGE}
            yield f"data: {json.dumps(usage)}\n\n"
        yield "data: [DONE]\n\n"


def _serve(app: FastAPI):
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", server, thread


async def _recreate_database() -> None:
    connection = await asyncpg.connect(_POSTGRES + "tomato")
    await connection.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
    await connection.execute(f"CREATE DATABASE {DATABASE}")
    await connection.close()


def sql(query: str, *args) -> list[asyncpg.Record]:
    async def run():
        connection = await asyncpg.connect(_POSTGRES + DATABASE)
        try:
            return await connection.fetch(query, *args)
        finally:
            await connection.close()

    return asyncio.run(run())


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url=_POSTGRES + DATABASE, redis_url=REDIS_URL,
        admin_token="admin-secret", eval_hooks_enabled=True,
        openai_api_key="key-openai", gemini_api_key="key-gemini", groq_api_key="key-groq",
        read_timeout_s=0.5, retry_backoff_s=0.01, breaker_open_s=0.5, usd_to_inr=100,
        eval_interval_s=0,
    )


@pytest.fixture(scope="session")
def _servers(settings):
    asyncio.run(_recreate_database())
    redis.Redis.from_url(REDIS_URL).flushdb()

    fake = FakeProvider()
    fake_url, *fake_server = _serve(fake.app)
    settings = settings.model_copy(update={
        f"{name}_base_url": f"{fake_url}/{name}" for name in ("openai", "gemini", "groq")})
    app = create_app(settings)
    url, *gateway_server = _serve(app)
    threading.Thread(
        target=lambda: asyncio.run(trace_worker.run(settings)), daemon=True).start()
    settings = settings.model_copy(update={"gateway_url": url})
    threading.Thread(
        target=lambda: asyncio.run(eval_worker.run(settings)), daemon=True).start()
    yield SimpleNamespace(fake=fake, app=app, url=url, settings=settings)
    for server, thread in (gateway_server, fake_server):
        server.should_exit = True
        thread.join(5)


@pytest.fixture
def fake(_servers) -> FakeProvider:
    _servers.fake.requests.clear()
    _servers.fake.small_requests.clear()
    _servers.fake.embedded.clear()
    _servers.fake.answers.clear()
    _servers.fake.small_answer = "NO"
    _servers.fake.embeddings_down = False
    _servers.app.state.chat._cache._embedder._paused_until = 0
    _servers.fake.closed_early.clear()
    _servers.app.state.chat._executor.breaker._circuits.clear()  # tests must not share outages
    return _servers.fake


@pytest.fixture
def gateway_url(_servers) -> str:
    return _servers.url


@pytest.fixture
def new_client(_servers, fake):
    """Creates a team with the given limits and returns an OpenAI client using its key.

    The cache is off unless asked for, so that every request reaches the fake provider."""

    def create(policy="cheapest", budget_tokens=None, cache=False, **limits) -> openai.OpenAI:
        reply = httpx.post(f"{_servers.url}/api/eval/team", json=limits)
        assert reply.status_code == 200, reply.text
        api_key = reply.json()["api_key"]
        sql("""UPDATE teams SET policy = $2, budget_tokens = $3, cache_enabled = $4
               WHERE id = (SELECT team_id FROM api_keys WHERE key_hash = $1)""",
            hash_key(api_key), policy, budget_tokens, cache)
        return openai.OpenAI(base_url=f"{_servers.url}/v1", api_key=api_key, max_retries=0)

    return create


@pytest.fixture
def client(new_client) -> openai.OpenAI:
    return new_client()


def trace_of(response) -> asyncpg.Record:
    """The saved trace of a response, once the worker has written it."""
    request_id = response.headers["x-request-id"]
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if rows := sql("SELECT * FROM traces WHERE request_id = $1", request_id):
            return rows[0]
        time.sleep(0.05)
    raise AssertionError(f"no trace for {request_id}")
