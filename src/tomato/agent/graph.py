"""The refund agent as a LangGraph graph:

    START -> model -> tools -> model -> ... -> END

`model` asks the gateway what to do next. If the answer asks for tools, `tools` runs them and
the graph goes back to `model`. Otherwise the answer is for the customer, and the graph ends.

Messages stay plain OpenAI dicts, not LangChain's classes, because those drop fields they do not
know. Gemini, for one, needs its own fields back with every tool call.
"""

import json
import operator
from collections.abc import Awaitable, Callable
from typing import Annotated, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

MAX_MODEL_CALLS = 6  # per message from the customer
GAVE_UP = "Sorry, I could not finish this. Please contact our support team."

AskModel = Callable[["State"], Awaitable[dict]]
UseTool = Callable[[str, str, dict], Awaitable[dict]]


class State(TypedDict):
    customer: str
    run_id: str
    messages: Annotated[list[dict], operator.add]  # what a node returns is appended
    model_calls: int


def build(ask_model: AskModel, use_tool: UseTool, memory: BaseCheckpointSaver):
    async def model(state: State) -> dict:
        if state["model_calls"] >= MAX_MODEL_CALLS:
            return {"messages": [{"role": "assistant", "content": GAVE_UP}]}
        return {"messages": [await ask_model(state)], "model_calls": state["model_calls"] + 1}

    async def tools(state: State) -> dict:
        results = []
        for call in state["messages"][-1]["tool_calls"]:  # in order, not at once
            function = call["function"]
            try:
                arguments = json.loads(function.get("arguments") or "{}")
                if not isinstance(arguments, dict):
                    raise ValueError
            except ValueError:
                result = {"ok": False, "error": "The arguments were not a JSON object"}
            else:
                result = await use_tool(state["customer"], function["name"], arguments)
            results.append({"role": "tool", "tool_call_id": call["id"],
                            "content": json.dumps(result, ensure_ascii=False)})
        return {"messages": results}

    def after_model(state: State) -> str:
        return "tools" if state["messages"][-1].get("tool_calls") else END

    graph = StateGraph(State)
    graph.add_node("model", model)
    graph.add_node("tools", tools)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", after_model, ["tools", END])
    graph.add_edge("tools", "model")
    return graph.compile(checkpointer=memory)
