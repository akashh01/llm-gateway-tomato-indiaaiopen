# Tomato AI Platform

An OpenAI-compatible LLM gateway. Built in iterations; so far: chat completions with
streaming and tool calls across OpenAI, Gemini and Groq.

## Run

1. Copy `.env.example` to `.env` and add at least one provider key.
2. Start the gateway:

       uv run uvicorn --factory tomato.gateway.app:create_app --port 8000

3. Point any OpenAI client at `http://127.0.0.1:8000/v1`.

There are no team API keys yet, so keep it on localhost.

## Test

    uv run pytest                          # fake provider, no keys needed
    uv run python scripts/live_check.py    # real providers, gateway must be running
