"""The refund agent's API. It talks to models only through the gateway, with its team's key.

It is a client of the platform and shares no code with the gateway. It runs inside the control
plane's process only because that is cheaper to host.
"""

import json
import logging
import uuid
from collections import OrderedDict
from typing import Literal
from uuid import UUID

import asyncpg
import httpx
from fastapi import APIRouter, HTTPException, Request
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, ConfigDict, Field

from tomato.agent import graph, orders
from tomato.shared import teams
from tomato.shared.config import Settings
from tomato.shared.demo import AGENT_PROMPT

logger = logging.getLogger(__name__)

RPM = 60
MAX_CONVERSATIONS = 200  # kept in memory; the oldest are forgotten


class ModelUnavailable(Exception):
    pass


class Agent:
    def __init__(self, pool: asyncpg.Pool, gateway_url: str, api_key: str):
        self._pool = pool
        self._http = httpx.AsyncClient(
            base_url=gateway_url, timeout=120, headers={"Authorization": f"Bearer {api_key}"})
        self._memory = InMemorySaver()
        self._graph = graph.build(self._ask_model, self._use_tool, self._memory)
        self._conversations: OrderedDict[str, None] = OrderedDict()

    async def close(self) -> None:
        await self._http.aclose()

    async def chat(self, customer: str, message: str, run_id: str) -> list[dict]:
        """The new messages of the conversation: tool calls, their results, and the reply."""
        # The customer is part of the id, so a conversation cannot change hands.
        thread = f"{customer}:{run_id}"
        self._conversations[thread] = None
        self._conversations.move_to_end(thread)
        if len(self._conversations) > MAX_CONVERSATIONS:
            await self._memory.adelete_thread(self._conversations.popitem(last=False)[0])

        config = {"configurable": {"thread_id": thread}}
        before = len((await self._graph.aget_state(config)).values.get("messages", []))
        state = await self._graph.ainvoke({
            "customer": customer, "run_id": run_id, "model_calls": 0,
            "messages": [{"role": "user", "content": message}]}, config)
        return state["messages"][before + 1:]

    async def _ask_model(self, state: graph.State) -> dict:
        body = {
            "model": "auto", "messages": state["messages"], "tools": orders.TOOLS,
            "prompt": {"name": AGENT_PROMPT, "variables": {"customer": state["customer"]}},
        }
        try:
            reply = await self._http.post(
                "/v1/chat/completions", json=body, headers={"X-Tomato-Run-Id": state["run_id"]})
        except httpx.HTTPError as exc:
            raise ModelUnavailable(type(exc).__name__) from exc
        if reply.status_code != 200:
            raise ModelUnavailable(reply.json().get("error", {}).get("code", reply.status_code))
        return reply.json()["choices"][0]["message"]

    async def _use_tool(self, customer: str, name: str, arguments: dict) -> dict:
        result = await orders.use_tool(self._pool, customer, name, arguments)
        logger.info("agent used tool=%r ok=%s", name[:50], result.get("ok", True))
        return result


async def start(settings: Settings, pool: asyncpg.Pool, team_id: UUID) -> Agent:
    if not await orders.list_all(pool):
        await orders.reset(pool)
    key = await teams.renew_key(pool, team_id, "refund agent", RPM)
    return Agent(pool, settings.gateway_url, key)


router = APIRouter()


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer: Literal[tuple(orders.CUSTOMERS)]
    message: str = Field(min_length=1, max_length=1000)
    run_id: uuid.UUID | None = None  # to continue a conversation


@router.get("/orders")
async def list_orders(request: Request) -> list[dict]:
    return await orders.list_all(request.app.state.pool)


@router.post("/orders/reset")
async def reset_orders(request: Request) -> list[dict]:
    await orders.reset(request.app.state.pool)
    return await orders.list_all(request.app.state.pool)


@router.post("/chat")
async def chat(body: ChatIn, request: Request) -> dict:
    run_id = str(body.run_id or uuid.uuid4())
    try:
        new = await request.app.state.agent.chat(body.customer, body.message, run_id)
    except ModelUnavailable as exc:
        logger.error("agent could not reach a model reason=%s", exc)
        raise HTTPException(503, f"The agent could not get an answer from a model ({exc}). "
                                 "Any refund it already made is shown under Orders.") from exc
    results = {m["tool_call_id"]: json.loads(m["content"]) for m in new if m["role"] == "tool"}
    steps = [{"tool": call["function"]["name"], "arguments": call["function"].get("arguments"),
              "result": results[call["id"]]}
             for m in new for call in m.get("tool_calls") or []]
    return {"run_id": run_id, "reply": new[-1].get("content") or graph.GAVE_UP, "steps": steps}
