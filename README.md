# Tomato AI Platform

An OpenAI-compatible LLM gateway in front of OpenAI, Gemini and Groq. Built in iterations; so
far: streaming and tool calls, team API keys, routing policies, fallback with a circuit breaker,
rate limits, token and ₹ budgets, guardrails, a semantic cache, a prompt registry with evals, a
trace per request, an admin UI with a dashboard, and a refund agent that runs on all of it.

## Run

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

Then create a team in the admin UI, or in one step with the test hook:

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

## Guardrails

- **Personal data:** email, PAN, phone and Aadhaar numbers are replaced with labels such as
  `[PHONE_1]` before anything else sees the request. Matching is loose on purpose: a harmless
  12-digit order number is hidden too. Not caught: disguised text ("ravi at gmail dot com"),
  numbers written as words, and text inside images. The model's reply is not redacted.
- **Blocked topics** (per team): the topic's own name is refused at once, and a small model
  judges the rest. Refusals are a 400 with code `blocked_topic`. If the check itself fails, the
  request gets a 503, because an outage must not switch the policy off.
- **JSON schema:** answers to a `response_format` of type `json_schema` are validated. A bad one
  is sent back to the model once with the error, then it is a 502 (`invalid_output`). Streams
  with a schema arrive only once the whole answer has been checked.

The gateway's own small-model calls are charged to the team.

## Semantic cache

On by default, per team. An answer is reused only if every step passes:

1. Everything but the last user message is identical: team, model, settings, earlier messages.
2. The last message is the same text (done, reuse it) or similar enough to an earlier one.
3. Its numbers and negations match.
4. A small model confirms it is the same question. The wording is then remembered.

Step 4 exists because similarity alone cannot tell. With `gemini-embedding-001`, on 20 question
pairs, rewordings scored 0.76 to 0.88 and *different* questions 0.67 to 0.86. The default
threshold is therefore a low 0.78. OpenAI's embedding model, used when there is no Gemini key,
has not been measured. The first use of a new wording costs one small-model call, which for
very short answers can cost more than answering again. Identical text is free.

Never cached: requests with tools or images, words such as "today" or "latest", requests that
contained personal data (two people's numbers get the same label), and chaos tests. Send
`Cache-Control: no-cache` to skip the cache.

Set `cache_enabled`, `cache_threshold` and `cache_ttl_s` (default one hour) on a team through the
control plane. `x-tomato-cache` says `hit`, `miss` or `bypass`, and `GET /admin/cache` gives the
hit rate per team. Embedding calls are not charged to teams.

## Prompt registry

Each team has its own prompts, with numbered versions that never change once saved. One version is
live. An app names the prompt instead of sending its text:

    {"model": "auto", "messages": [{"role": "user", "content": "It arrived cold"}],
     "prompt": {"name": "refund-decision", "variables": {"item": "Biryani", "total": 320, "hours": 2}}}

- The gateway fills in the `{{blanks}}` and adds the result as the first system message. With the
  OpenAI SDK, send `prompt` in `extra_body`. Add `"version": 2` to use one that is not live.
- **Promote** a version in the admin UI and the gateway serves it within 10 seconds, without a
  deploy. To go back, promote the old one.
- A missing variable or an unknown prompt is a 400 (`invalid_prompt`). Redaction and blocked topics
  also cover what is filled in. The version is part of the cache key, so a new version never gets
  the old one's answers. `x-tomato-prompt` and the trace say which version answered.

## Evals

A dataset is a list of cases: variables, the user's message, and the right answer. A run sends every
case to up to two versions on up to two models, and shows accuracy, average latency and cost.

- An answer is right if it equals the expected one, ignoring capitals and the punctuation around
  it. So evals suit prompts that answer with a label. Calls that failed are counted apart.
- The eval worker is an ordinary client of the gateway with a key of that team, so runs are traced,
  and paid from the team's budget. If it stops, the run continues later where it was.
- Runs skip the cache, and send `X-Tomato-Fallback: off`, because an answer from another model would
  count for the wrong one. Such requests do not open the circuit breaker, so an eval that reaches a
  rate limit cannot take a model away from real traffic. It still uses up the same provider quota.
- `EVAL_INTERVAL_S` (default 4) spaces the calls to each model, for free tiers. Lower it on paid ones.

## Refund agent

An example app in `src/tomato/agent/`: a customer asks for a refund, and the agent looks up mock
orders, refunds, or passes the case to a person. It is a LangGraph graph with two nodes, `model` and
`tools`. It reaches models only through the gateway, as the team *Refund Support*, and its
instructions are the registry prompt `refund-agent`.

- The rules about money are in code (`orders.py`), not in the prompt: one refund per order, at most
  its total, within 24 hours of delivery, and a person decides above ₹500. A model that was tricked
  still cannot break them. It can only see the orders of the customer in the chat.
- It stops after 6 model calls per message. Every call carries `X-Tomato-Run-Id`, so the UI can
  show the traces of one conversation together.
- Conversations are kept in memory (the last 200), so a restart forgets them. The mock orders are
  shared by everyone; **Reset orders** restores them.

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
logged or traced. The cache does store questions and answers, until they expire.

## Admin UI

A small React app in `admin-ui/`, served by the control plane as plain files, so the UI and its
API share one address. It has a dashboard (p50 and p95 latency, error rate, spend and cache hit
rate, in total and by team), the trace of every request, teams with their keys, budgets and
policies, prompts, evals, and the refund agent.

| Login | Can do |
|---|---|
| `admin` (`ADMIN_PASSWORD`) | Everything |
| `judge` (`JUDGE_PASSWORD`) | See everything. Create teams with a budget of up to ₹50, and change only the teams made with this login, with their prompts and evals. Chat with the refund agent |

- The server enforces these limits, not just the buttons. An account without a password is off.
- A login is a signed cookie that lasts 12 hours. Page scripts cannot read it, and changing the
  password ends it. After 10 wrong passwords in a minute, that account has to wait.
- Scripts can send `Authorization: Bearer <ADMIN_TOKEN>` instead, which counts as `admin`.
- **Latency** covers successful requests that reached a provider, because cache hits would make
  providers look faster. **Errors** are 5xx and broken streams, as a share of the requests that
  were let in. Limits, blocked topics and invalid requests are counted apart, as **refused**.
- To work on the UI, run `npm run dev` in `admin-ui/` next to `scripts/dev.py`.

## Add or change a provider

Each provider has its own file in `src/tomato/gateway/providers/`. Shared HTTP, streaming
and error handling is in `base.py`; a provider can override any of it.

## Test

    uv run pytest                          # fake providers; needs docker compose up
    uv run python scripts/live_check.py    # real providers; needs scripts/dev.py running
    uv run python scripts/live_features.py # guardrails and cache; wait a minute in between
