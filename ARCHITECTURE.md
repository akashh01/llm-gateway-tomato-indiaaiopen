# Architecture

One gateway that all of Tomato's teams use to reach language models. It decides who may ask, which
model answers, what it costs, and leaves a record of every request.

## The parts

```mermaid
flowchart LR
    app[Team apps<br/>any OpenAI client] -->|/v1/chat/completions| gw
    agent[Refund agent<br/>LangGraph] -->|/v1/chat/completions| gw
    evals[Eval worker] -->|/v1/chat/completions| gw

    subgraph hot [Hot path]
        gw[Gateway]
    end

    gw --> prov[Providers<br/>OpenAI, Gemini, Groq]
    gw <-->|limits, holds| redis[(Redis)]
    gw <-->|keys, prompts, cache| pg[(Postgres<br/>+ pgvector)]
    gw -.->|traces, later| redis
    redis -.-> tw[Trace worker] -.-> pg

    ui[Admin UI<br/>React] --> cp[Control plane] <--> pg
    cp --> agent
```

| Part | Job | If it stops |
|---|---|---|
| Gateway (`gateway/`) | Serves requests | No answers |
| Control plane (`control/`) | Admin UI and its API: teams, keys, prompts, dashboard. Also the MCP server | Requests go on; nobody can change settings |
| Trace worker (`workers/traces.py`) | Moves traces from Redis to Postgres | Requests go on; the dashboard falls behind, then catches up |
| Eval worker (`workers/evals.py`) | Compares prompt versions and models | Runs wait, then continue where they were |
| Refund agent (`agent/`) | Example app, an ordinary client of the gateway | Only the demo stops |

They are separate programs that share only Postgres and Redis. The free host offers one process, so
there `server.py` runs all of them behind one address. `scripts/dev.py` runs them apart.

## What happens to a request

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28, "nodeSpacing": 40}}}%%
flowchart TD
    start([App sends a chat request]) --> key{{"Step 1: Known key?"}}
    key -->|no| r401[/401 invalid key/]
    key -->|yes| prompt[Step 2: Fill in the team's prompt, if named<br/>Hide personal data<br/>List the models to try]
    prompt --> limits{{"Step 3: Within rate limit and budget?"}}
    limits -->|no| r429[/429 refused/]
    limits -->|yes, cost held| topics{{"Step 4: Blocked topic?"}}
    topics -->|yes| r400[/400 blocked/]
    topics -->|no| cache{{"Step 5: Same question<br/>answered before?"}}
    cache -->|hit| settle
    cache -->|miss, or not allowed| model[Step 6: Ask the first model<br/>Retry once, then the next model]
    model -->|all failed| r503[/503 all models failed/]
    model -->|answered| schema{{"Step 7: JSON schema asked for?"}}
    schema -->|no| save[Keep the answer for the cache, if allowed]
    schema -->|yes, and it fits,<br/>if needed after one repair| save
    schema -->|still wrong| r502[/502 invalid output/]
    save --> settle[Step 8: Replace the hold with the real cost]
    settle --> answer([The answer is complete])
    settle -.->|in the background| trace[(Trace saved)]
```

| Kind of request | Way through |
|---|---|
| New question | All steps, one model call |
| Same question, same words | Answered at step 5: no model call at all, unless the team has blocked topics |
| Same question, other words | Answered at step 5, after a small model confirms it is the same |
| The first model is down | Step 6 moves to the next one. The app still gets a 200, with `x-tomato-fallback: true` |
| Has tools, an image, personal data, "today", or is a chaos test | Skips the cache |
| Streamed | The same, but chunks pass through as they arrive, and step 8 runs before the final `[DONE]` |
| Streamed, with a JSON schema | Waits for the whole answer, because sent text cannot be taken back |
| Over the limit or budget | Stops at step 3. Nothing is spent |

**The order matters.** Personal data is hidden before anything is logged, cached or sent. Limits come
before every step that costs money. The cache comes after the topic check, so a blocked question cannot
be answered from it. Requests that are refused after step 1 are traced too.

**Where the hot path ends:** when the cost is settled in Redis, one small script. That happens before
the caller sees the end of the answer, so their next request already counts this one. Writing the
trace is not part of it: the request puts it in a list in memory and never waits.

### 1. Key

Only a SHA-256 hash of each key is stored. The gateway remembers who a key belongs to for 10 seconds, so
most requests skip Postgres, and a change to a team or key takes up to 10 seconds to apply.

### 2. Prompt, personal data and model order

- An app can name one of its team's prompts instead of sending the text. See
  [Prompt registry](#prompt-registry).
- **Personal data:** email, PAN, phone and Aadhaar numbers are replaced with labels such as `[PHONE_1]`.
  They are found with patterns, not a model: free, instant, and the same every time. Matching is loose on
  purpose, so a harmless 12-digit order number is hidden too. Not caught: disguised text ("ravi at gmail
  dot com"), numbers written as words, and text inside images. The model's reply is not redacted.
- **Model order:** the policy (`cheapest`, `fastest` or `best`) is a list of models. Prices and lists are
  in `gateway/catalog.py`.

### 3. Rate limit and budget

- Requests per minute are per key, over a sliding minute. Budgets are per team and calendar month (IST).
- The cost is known only after the answer. If each request just compared "spent" with "budget", a hundred
  at once would all pass. So each one places a **hold** for its estimated cost, and holds count as spent.
  Checking and holding is one Lua script in Redis, so nothing can happen in between.
- A hold left behind by a crash expires after 10 minutes.

### 4. Blocked topics

Each team can have its own. The topic's own name is refused at once. The rest needs meaning, so a small
model judges it, and its verdict is remembered. A refusal is a 400 with code `blocked_topic`. If the
check itself fails, the request gets a 503.

### 5. Semantic cache

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28, "nodeSpacing": 40}}}%%
flowchart TD
    q([Question]) --> may{{"May it be cached?"}}
    may -->|no| bypass([Bypass: ask a model])
    may -->|yes| exact{{"Same words, same context?"}}
    exact -->|yes| hit([Hit: reuse the answer])
    exact -->|no| near{{"Similar one in the same context?<br/>Embedding score 0.78 or more"}}
    near -->|no| miss([Miss: ask a model])
    near -->|yes| details{{"Same numbers and negations?"}}
    details -->|no| miss
    details -->|yes| judge{{"Small model: same question?"}}
    judge -->|no, unsure or error| miss
    judge -->|yes| learn[Remember this wording] --> hit
```

"Capital of Austria" and "capital of Australia" look almost the same to an embedding. With
`gemini-embedding-001`, on 20 question pairs, rewordings scored 0.76 to 0.88 and *different* questions
0.67 to 0.86, so no threshold separates them. Similarity therefore only finds candidates, and the later
checks decide. OpenAI's embedding model, used when there is no Gemini key, has not been measured.

- **Same context** means the same team, prompt version, settings and earlier messages.
- **Never cached:** requests with tools or images, words such as "today" or "latest", requests that
  contained personal data (two people's numbers get the same label), and chaos tests.
  `Cache-Control: no-cache` skips the cache.
- **Cost:** identical text is free. A new wording costs one small-model call the first time, which for
  very short answers can cost more than answering again. Embedding calls are not charged to teams.
- **Settings per team:** `cache_enabled`, `cache_threshold` and `cache_ttl_s` (one hour by default).
  `x-tomato-cache` says `hit`, `miss` or `bypass`, and `GET /admin/cache` gives the hit rate per team.

### 6. Models, fallback and the circuit breaker

| The provider answers | What the gateway does |
|---|---|
| 429 or 5xx | One retry after a short random wait, then the next model. A `Retry-After` of more than a second skips the retry |
| 404, a retired model | The same as a 5xx |
| Timeout, or it rejects our key | No retry, and that provider's other models are skipped too |
| 400 | Returned to the caller, because another model would not help |

A stream can switch models only until its first chunk. After that, the error is sent inside the stream.

```mermaid
stateDiagram-v2
    direction LR
    Closed: Closed<br/>calls go through
    Open: Open<br/>model is skipped
    HalfOpen: Half-open<br/>one trial request
    [*] --> Closed
    Closed --> Open: 5 failures in a row
    Open --> HalfOpen: after 30 seconds
    HalfOpen --> Closed: trial works
    HalfOpen --> Open: trial fails
```

Each model has its own circuit, so callers do not wait on a dead model. Each gateway process keeps its
own circuits. `X-Tomato-Chaos: fail-provider=<name>` skips a provider for one request. Chaos tests and
evals do not count as failures, so they cannot take a model away from real traffic.

### 7. JSON schema

Answers to a `response_format` of type `json_schema` are validated. A bad one is sent back to the model
once with the error. If it is still wrong, the caller gets a 502 (`invalid_output`).

### 8. Cost and trace

- The hold is replaced with the cost of the provider's own token counts. The gateway's own small-model
  calls are charged to the team as well.
- If a caller hangs up mid-stream, the provider never reports usage, so the charge is an estimate
  (`usage_estimated` in the trace).
- Every log line carries the request id, which callers get back as `x-request-id`. It is also the key of
  the request's trace. Message content, tool arguments and keys are never logged or traced. The cache
  does store questions and answers, until they expire.

## Around the gateway

### Prompt registry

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

### Evals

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

### Refund agent

An example app in `src/tomato/agent/`: a customer asks for a refund, and the agent looks up mock
orders, refunds, or passes the case to a person. It is a LangGraph graph with two nodes, `model` and
`tools`. It reaches models only through the gateway, as the team *Customer Support*, and its
instructions are the registry prompt `refund-agent`.

- The rules about money are in code (`orders.py`), not in the prompt: one refund per order, at most
  its total, within 24 hours of delivery, and a person decides above ₹500. A model that was tricked
  still cannot break them. It can only see the orders of the customer in the chat.
- It stops after 6 model calls per message. Every call carries `X-Tomato-Run-Id`, so the UI can
  show the traces of one conversation together.
- Conversations are kept in memory (the last 200), so a restart forgets them. The mock orders are
  shared by everyone; **Reset orders** restores them.

### MCP server

`/mcp` lets an AI app ask about the platform in plain words: "which team spent the most yesterday?". It
is part of the control plane (`control/mcp.py`), so the gateway does not depend on it.

| Tool | Answers |
|---|---|
| `team_usage` | Who spent the most in a period, with requests, errors, latency and cache hits |
| `budget_status` | Who is closest to this month's budget |
| `model_usage` | Which models answered, and what they cost |
| `recent_problems` | What failed or was refused, and why |

- **The caller's AI does the thinking.** The tools only return numbers and never call a model, so a
  question costs the platform nothing in tokens.
- **It cannot change anything.** There are only these four tools, no free SQL, and they run in read-only
  database transactions of at most 5 seconds per query. The access it needs is separate from the admin's.
- **Periods have names** (`yesterday`, `last_7_days`), because an AI often gets today's date wrong. They
  are Indian days, like the budgets.
- **Nothing is hidden silently.** Lists stop at 20 rows but the total covers all. Teams made by automated
  tests are left out unless asked for, and the answer says how much that was.
- It keeps no sessions, so a restart or a second server breaks nothing.

### Admin UI and logins

`admin` sees all teams. A team's login sees only its own data, and gets a 404 for the id of anything
else. It can manage its keys, prompts and evals but not its budget, topics or routing: a limit you can
raise yourself is not a limit. The server checks all of this, not the UI.

**Limitation:** only two example teams have a login, and their names are fixed in code. The other teams
use the gateway with API keys, and only the admin can see their data. A real rollout to 40 teams needs
user accounts that belong to teams, with roles and single sign-on. That would replace `auth.py`; the
rest already asks only "is this the admin, and if not, which team?".

- A login is a signed cookie that lasts 12 hours. Page scripts cannot read it, and changing the
  password ends it. After 10 wrong passwords in a minute, that account has to wait.
- Scripts can send `Authorization: Bearer <ADMIN_TOKEN>` instead, which counts as `admin`.
- **Latency** covers successful requests that reached a provider, because cache hits would make
  providers look faster. **Errors** are 5xx and broken streams, as a share of the requests that
  were let in. Limits, blocked topics and invalid requests are counted apart, as **refused**.

### Add or change a provider

Each provider has its own file in `src/tomato/gateway/providers/`. Shared HTTP, streaming
and error handling is in `base.py`; a provider can override any of it.

## Data model

```mermaid
erDiagram
    teams ||--o{ api_keys : has
    teams ||--o{ prompts : owns
    prompts ||--|{ prompt_versions : "never change"
    teams ||--o{ datasets : owns
    teams ||--o{ eval_runs : pays
    eval_runs ||--o{ eval_results : has
    teams ||--o{ cache_entries : "never shared"
    teams ||..o{ traces : "no foreign key"
    eval_results |o..o| traces : "request_id"
```

- **teams**: routing policy, monthly budget, blocked topics, cache settings, and the login if it has one.
- **api_keys**: only a SHA-256 hash of the key, so a leaked database gives nobody access.
- **traces**: one row per request, also refused and failed ones: models tried, tokens, ₹, latency,
  prompt version, and what the gateway itself asked a small model. Never the messages. No foreign
  keys, because a trace must outlive its team and must never fail to save.
- **eval_results** link to the trace for cost and latency instead of repeating them.
- **Redis** holds what changes with every request: requests in the last minute, this month's spend,
  and holds. If it is lost, spend is counted again from the traces.

## Trade-offs

| Decision | Why | What it costs |
|---|---|---|
| If Redis is down, requests go on **without limits** | An outage of our counter should not stop 40 teams | A team can overspend for a while. It is logged loudly |
| If the topic check is down, requests are **refused** | An outage must not switch a policy off | Teams with blocked topics depend on a small model |
| Traces are sent in the background | Requests never wait for them | A crash loses the few not yet in Redis. If Redis is down for long, the oldest wait and new ones are dropped |
| Circuits are kept in each process's memory | No network call to check, nothing else to fail | Several gateways each have to notice an outage |
| Keys, budgets and live prompts are remembered for 10 s | Most requests skip those queries | A revoked key works for up to 10 s more |
| Answers with a JSON schema are not streamed live | Text already sent cannot be taken back | The caller waits for the whole answer |
| Requests are let in while any budget is left | Simple, and callers are rarely refused wrongly | The last one can go slightly over |
| Postgres for vectors too | One database to run and back up. A lookup only searches one team's entries with the same context | A team with very many entries would need an index |
| Logins only for `admin` and two example teams | Enough to show that teams are separate, without building user management | Other teams depend on the admin to see their traces, and there is no record of which person did something. Next: single sign-on, with people assigned to teams |
| The MCP server has four fixed tools, not free SQL | An AI cannot read key hashes, change data or run a heavy query | A new kind of question needs a new tool |
| Refund rules are in code, not in the prompt | A tricked model still cannot refund too much | Changing a rule needs a deploy |

## What breaks first at 10x

1. **Provider rate limits.** Already the tightest limit on free keys. Fix: paid tiers, several keys per
   provider, and a fair share per team so that one cannot use up the quota.
2. **The single process.** On the free host one small CPU runs everything. The gateway keeps no state
   that must be shared, so run several and move the control plane and workers out. That is a change of
   deployment, not of code. Their circuits would be separate, and the refund agent's chats would have to
   move out of memory.
3. **Postgres connections and the cache lookup**, the only heavy query on the hot path. Fix: a bigger
   pool, a read replica or a vector index, and exact matches in Redis first.
4. **The traces table.** The dashboard computes percentiles from raw rows. Fix: partition by month,
   keep hourly totals, delete old rows.
5. **Redis**, last. Each request needs a few small commands. All keys of a team would have to be placed
   together before it could be split over several servers.

## Limits of the live demo

- The free host sleeps after 15 minutes without traffic and has a tenth of a CPU, so its latency says
  little about the design.
- Free Redis forgets everything on a restart: spend is counted again, rate windows start afresh.
- `/api/eval/team` is open, because graders need it. Its teams get a ₹50 budget unless asked otherwise.
