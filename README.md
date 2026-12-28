# Tomato AI Platform

*Built for the India AI Open, Round 2 challenge (AI Engineer, Scale).*

One OpenAI-compatible gateway that all of Tomato's teams use to reach language models. It checks each
team's key, limits and budget, hides personal data, picks a model, switches to another provider when
one fails, and records what every request cost. A refund agent runs on top of it as an example app.

**Live:** https://tomato-ai-platform-e3sj.onrender.com

**Design, data model and trade-offs:** [ARCHITECTURE.md](ARCHITECTURE.md)

```mermaid
flowchart LR
    app[Team apps] --> gw[Gateway]
    agent[Refund agent] --> gw
    evals[Eval worker] --> gw
    gw --> prov[OpenAI, Gemini, Groq]
    gw <-->|limits, budgets| redis[(Redis)]
    gw <-->|keys, prompts, cache| pg[(Postgres)]
    redis -.->|traces| tw[Trace worker] -.-> pg
    ui[Admin UI] --> cp[Control plane] <--> pg
```

## Try the live site

Create a team and get its key. All fields in the body are optional:

    curl -X POST https://tomato-ai-platform-e3sj.onrender.com/api/eval/team \
      -H "Content-Type: application/json" -d '{"rpm": 20, "budget_inr": 10}'

Then ask something. Use the same address with `/v1` as `base_url` in any OpenAI client:

    curl https://tomato-ai-platform-e3sj.onrender.com/v1/chat/completions \
      -H "Authorization: Bearer <api_key>" -H "Content-Type: application/json" \
      -d '{"model": "auto", "messages": [{"role": "user", "content": "Why is the sky blue?"}]}'

- Add `-i` to see which provider answered, and `-H "X-Tomato-Chaos: fail-provider=groq"` to watch it
  switch to another one.
- For the admin UI, open the live address and use one of these test logins.
  [What each login can do](#admin-ui).

  | Username | Password | Sees |
  |---|---|---|
  | `admin` | Changed, see the note | Every team, including those made with `/api/eval/team` |
  | `support` | `Messi@2022` | Only Customer Support, with the refund agent |
  | `restaurants` | `Neymer@2023` | Only Restaurant Partners |

  > **Note:** for safety, the `admin` password was changed after the automated tests on this project had
  > run. If you need it, please contact me.
- The site runs on a free host. If nobody has used it for 15 minutes, the first request can take
  about a minute.

## Endpoints

All of them share the live address.

| Endpoint | What it does |
|---|---|
| `POST /v1/chat/completions` | Chat in OpenAI's format, with `stream`, `tools` and `response_format`. Needs a team's API key: `Authorization: Bearer <api_key>` |
| `POST /api/eval/team` | Creates a team and returns `{"api_key": "..."}`. Optional body: `rpm`, `budget_inr`, `blocked_topics` |
| `GET /api/eval/providers` | Lists the providers that are set up: `{"providers": ["gemini", "groq"]}` |
| `GET /healthz` | Says whether the server is up |
| `/admin/...` | What the admin UI uses. Needs a login. Documented at [`/docs`](https://tomato-ai-platform-e3sj.onrender.com/docs) |

Request headers for `/v1/chat/completions`, all optional:

| Header | Effect |
|---|---|
| `X-Tomato-Chaos: fail-provider=groq` | Treats that provider as down, for this request only |
| `Cache-Control: no-cache` | Skips the cache |
| `X-Tomato-Fallback: off` | Uses only the first model, without switching |

Response headers: `x-tomato-provider`, `x-tomato-model`, `x-tomato-fallback`, `x-tomato-cache`,
`x-tomato-prompt` and `x-request-id`.

## Feature status

| Feature | Status |
|---|---|
| [OpenAI-compatible gateway](ARCHITECTURE.md#what-happens-to-a-request): streaming, tool calls, team keys | Done |
| [Routing](ARCHITECTURE.md#6-models-fallback-and-the-circuit-breaker) by policy, retries, fallback, circuit breaker, chaos header | Done |
| [Limits](ARCHITECTURE.md#3-rate-limit-and-budget): requests per minute per key, monthly ₹ and token budgets per team | Done |
| [Semantic cache](ARCHITECTURE.md#5-semantic-cache): reuses an answer only after a small model confirms it is the same question | Done |
| Guardrails: [personal data](ARCHITECTURE.md#2-prompt-personal-data-and-model-order), [blocked topics](ARCHITECTURE.md#4-blocked-topics), [JSON schema](ARCHITECTURE.md#7-json-schema) with one repair | Done |
| [Prompt registry](ARCHITECTURE.md#prompt-registry) with versions, and [evals](ARCHITECTURE.md#evals) | Done |
| [Traces](ARCHITECTURE.md#8-cost-and-trace), and a dashboard with latency, errors, spend and cache hits | Done |
| [Refund agent](ARCHITECTURE.md#refund-agent) (LangGraph) | Done |
| Admin UI for teams, keys, budgets and policies | Done. [Only two teams have a login](#known-limitation-only-two-teams-can-log-in) |
| Deployment | Done, on free hosting |
| Load test | Done, [results below](#load-test) |
| [MCP server](ARCHITECTURE.md#mcp-server): lets an AI app ask "which team spent the most yesterday?" | Done, read-only, not open to the public |
| Shadow traffic, A/B routing, personal data in Hindi | Not built |

How each part works, with a diagram of what happens to a request, is in
[ARCHITECTURE.md](ARCHITECTURE.md#what-happens-to-a-request).

The live site uses Gemini and Groq. It has no OpenAI key.

## Load test

Run from a laptop against the live site, which is on a free host with a tenth of a CPU. The script
first checks chat, streaming, tools, failover, limits and blocked topics, and all of those checks
passed.

> **Note:** Groq's free plan allows only 100 requests a day per model. Once that is used up, the load
> test may fail, because the check that switches Gemini off has only Groq left to answer. Normal
> requests switch to Gemini, as long as its own free limit lasts.

| Test | Result | p50 | p95 |
|---|---|---|---|
| 50 health checks at once: network and server only | All answered | 292 ms | 431 ms |
| Cached streams, one at a time (10): first byte | | 138 ms | 174 ms |
| 50 cached streams at once, 4 rounds: first byte | 200 of 200 complete, 28 a second | 1,174 ms | 1,844 ms |
| 10 different questions at once, answered by a real model: whole reply | 10 of 10 | 1,557 ms | 1,797 ms |

- The 50 streams repeat one cached question, so they measure the gateway and not a provider. More real
  requests would use up the free model quota.
- Nothing failed at 50 at once, but requests queue for the small CPU: the first byte takes about 1.2
  seconds instead of 0.14. This says how the free host copes, not how fast the design can be.
- To repeat it: `uv run python scripts/load_test.py https://tomato-ai-platform-e3sj.onrender.com`

## Choosing a model

| `model` | What happens |
|---|---|
| `cheapest`, `fastest`, `best` | That policy, for this request |
| A model name, e.g. `gpt-6-luna` | That model first, then the team's policy |
| `auto`, or any unknown name | The team's policy |

Prices and the order of each policy are in `src/tomato/gateway/catalog.py`. The response headers
`x-tomato-provider`, `x-tomato-model` and `x-tomato-fallback` say what answered.

## Admin UI

A small React app in `admin-ui/`, served by the control plane as plain files, so the UI and its
API share one address. It has a dashboard (p50 and p95 latency, error rate, spend and cache hit
rate, in total and by team), the trace of every request, teams with their keys, budgets and
policies, prompts, evals, and the refund agent.

| Login | Can do |
|---|---|
| `admin` (`ADMIN_PASSWORD`) | Everything |
| `support` (`SUPPORT_PASSWORD`) | The team *Customer Support*: its own dashboard, traces, API keys, prompts and evals, and the refund agent |
| `restaurants` (`RESTAURANTS_PASSWORD`) | The same for the team *Restaurant Partners*, without the refund agent |

- Teams cannot see each other. Only the admin creates teams and sets budgets, blocked topics and
  routing.
- The server enforces these limits, not just the buttons. An account without a password is off.

### Known limitation: only two teams can log in

There are three fixed logins: `admin`, and one each for two example teams. Every other team, made in
the admin UI or with `/api/eval/team`, gets API keys but no login. Its limits, traces and spend work
the same, but only `admin` can look at them.

- **Why:** the two logins show that teams are kept apart. User management was left out for time.
- **To see your own requests as a team:** log in as `restaurants`, create a key under **My team > API
  keys**, send requests with it, and open **Traces**.
- **Next step:** user accounts that belong to teams and have roles, with single sign-on. The server
  already checks every admin request against the user's team, so only the login itself would change.

## Run it locally

Not needed to try the platform: the live site has everything.

<details>
<summary>Setup, tests and UI development</summary>

### Setup

Needs [uv](https://docs.astral.sh/uv/) and Docker.

1. Copy `.env.example` to `.env` and add your provider keys. Fallback needs at least two.
   For the admin UI, also choose an `ADMIN_PASSWORD`.
2. `docker compose up -d --wait` starts Postgres and Redis.
3. Build the admin UI, once and after changing it. Needs [Node](https://nodejs.org) 22 or newer:
   `cd admin-ui`, `npm ci`, `npm run build`, `cd ..`
4. `uv run python scripts/dev.py` starts all three services:

| Service | Where | Job |
|---|---|---|
| Gateway | `127.0.0.1:8000` | Serves `/v1/chat/completions` |
| Control plane | `127.0.0.1:8001` | The admin UI, its API (documented at `/docs`), and the refund agent |
| Workers | | Move traces from the queue into Postgres, and run evals |

If port 8000 or 8001 is taken, set `GATEWAY_PORT` or `CONTROL_PORT` before step 4.

Then create a team in the admin UI, or in one step with the test hook, which needs
`EVAL_HOOKS_ENABLED=true` in `.env`:

    curl -X POST http://127.0.0.1:8000/api/eval/team

Point any OpenAI client at `http://127.0.0.1:8000/v1` with the key you get back.

### Tests

    uv run pytest                          # fake providers; needs docker compose up
    uv run python scripts/live_check.py    # real providers; needs scripts/dev.py running
    uv run python scripts/live_features.py # guardrails and cache; wait a minute in between

### UI development

To work on the UI, run `npm run dev` in `admin-ui/` next to `scripts/dev.py`.

</details>

## AI usage

Claude Code was used for coding. I made the architectural decisions, choosing between options we
discussed, and tested the results.
