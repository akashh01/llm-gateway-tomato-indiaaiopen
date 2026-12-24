# Tomato AI Platform

An OpenAI-compatible LLM gateway in front of OpenAI, Gemini and Groq. Built in iterations; so
far: streaming and tool calls, team API keys, routing policies, fallback with a circuit breaker,
rate limits, token and ₹ budgets, and a trace per request.

## Run

Needs [uv](https://docs.astral.sh/uv/) and Docker.

1. Copy `.env.example` to `.env` and add your provider keys. Fallback needs at least two.
2. `docker compose up -d --wait` starts Postgres and Redis.
3. `uv run python scripts/dev.py` starts all three services:

| Service | Where | Job |
|---|---|---|
| Gateway | `127.0.0.1:8000` | Serves `/v1/chat/completions` |
| Control plane | `127.0.0.1:8001/docs` | Manages teams, keys, budgets and policies |
| Trace worker | | Moves traces from the queue into Postgres |

If port 8000 or 8001 is taken, set `GATEWAY_PORT` or `CONTROL_PORT` before step 3.

Then create a team through the control plane, or in one step with the test hook:

    curl -X POST http://127.0.0.1:8000/api/eval/team

Point any OpenAI client at `http://127.0.0.1:8000/v1` with the key you get back.

## Choosing a model

| `model` | What happens |
|---|---|
| `cheapest`, `fastest`, `best` | That policy, for this request |
| A model name, e.g. `gpt-6-luna` | That model first, then the team's policy |
| `auto`, or any unknown name | The team's policy |

Prices and the order of each policy are in `src/tomato/gateway/catalog.py`. The response headers
`x-tomato-provider`, `x-tomato-model` and `x-tomato-fallback` say what answered.

## When a provider fails

- 429, 5xx: one retry after a short random wait, then the next model. A `Retry-After` of more
  than a second skips the retry.
- Timeouts and rejected provider keys: no retry, and that provider's other models are skipped too.
- 404 (a retired model) is treated like a 5xx.
- 400: returned to the caller, since another model would not help.
- Five failures in a row open that model's circuit. It is skipped for 30 seconds, then one trial
  request decides whether it closes. Each gateway process keeps its own circuits.
- A stream can only switch models before its first chunk. After that, the error is sent inside
  the stream.

`X-Tomato-Chaos: fail-provider=<name>` skips a provider for one request. It never affects the
circuit breaker, so a test cannot disturb other teams.

## Limits

- Requests per minute are per key, over a sliding minute. Budgets are per team and calendar
  month (IST).
- A request holds an estimated cost while it runs, then is charged the provider's own token
  counts. Requests are let in while any budget remains after holds, so the last one can go
  slightly over.
- If a caller hangs up mid-stream, the provider never reports usage, so the charge is an estimate
  (`usage_estimated` in the trace).
- Changes to a team or key take up to 10 seconds to reach the gateway.
- If Redis is down, requests continue **without limits** and `LIMITS NOT ENFORCED` is logged.

## Logs and traces

Every log line carries the request id, which callers also get back as `x-request-id`. It is the
key of the request's row in the `traces` table. Message content, tool arguments and keys are never
logged or traced.

## Add or change a provider

Each provider has its own file in `src/tomato/gateway/providers/`. Shared HTTP, streaming
and error handling is in `base.py`; a provider can override any of it.

## Test

    uv run pytest                          # fake providers; needs docker compose up
    uv run python scripts/live_check.py    # real providers; needs scripts/dev.py running
