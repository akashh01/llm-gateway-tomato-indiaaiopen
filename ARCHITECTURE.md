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
| Control plane (`control/`) | Admin UI and its API: teams, keys, prompts, dashboard | Requests go on; nobody can change settings |
| Trace worker (`workers/traces.py`) | Moves traces from Redis to Postgres | Requests go on; the dashboard falls behind, then catches up |
| Eval worker (`workers/evals.py`) | Compares prompt versions and models | Runs wait, then continue where they were |
| Refund agent (`agent/`) | Example app, an ordinary client of the gateway | Only the demo stops |

They are separate programs that share only Postgres and Redis. The free host offers one process, so
there `server.py` runs all of them behind one address. `scripts/dev.py` runs them apart.

## One request

```mermaid
sequenceDiagram
    participant A as App
    participant G as Gateway
    participant R as Redis
    participant P as Postgres
    participant M as Provider
    A->>G: chat request with team key
    G->>P: whose key? (remembered for 10 s)
    G->>G: fill in the prompt, hide personal data, choose models
    G->>R: within the rate limit and budget? place a hold
    G->>G: blocked topic? (small model, only if the team has any)
    G->>P: asked before? (cache)
    G->>M: first model, else retry, else the next one
    M-->>G: answer or first chunk
    G-->>A: answer, streamed as it arrives
    G->>R: replace the hold with the real cost
    Note over A,R: The hot path ends here
    G-)R: trace, sent in the background
    R-)P: trace worker saves it
```

The order matters. Personal data is hidden before anything is logged, cached or sent. Limits come
before every step that costs money. The cache comes after the topic check, so a blocked question
cannot be answered from it.

**Where the hot path ends:** when the cost is settled in Redis, one small script. That happens before
the caller sees the end of the answer, so their next request already counts this one. Writing the
trace is not part of it: the request puts it in a list in memory and never waits.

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

## How the main pieces work

### Fallback and the circuit breaker

Each policy is a list of models. A 429 or 5xx gets one retry after a short random wait, then the next
model. A timeout is not retried, because the caller has waited long enough. A 400 is returned, because
another model would not help. A stream can switch models only until its first chunk.

Each model has a circuit: **closed** (normal), **open** after 5 failures in a row (skipped at once, so
callers do not wait on a dead model), and after 30 seconds **half-open**: one trial request goes
through. If it works the circuit closes, otherwise it opens for another 30 seconds. Chaos tests and
evals do not count as failures, so they cannot take a model away from real traffic.

### Budgets under parallel requests

The cost is known only after the answer. If each request just compared "spent" with "budget", a hundred
at once would all pass. So each one places a **hold** for its estimated cost, and holds count as spent.
Checking and holding is one Lua script in Redis, so nothing can happen in between. A hold left behind by
a crash expires after 10 minutes.

### A cache that avoids wrong answers

"Capital of Austria" and "capital of Australia" look almost the same to an embedding. In our measurements
rewordings scored 0.76 to 0.88 and different questions 0.67 to 0.86, so no threshold separates them.
Similarity therefore only finds candidates. An answer is reused only if:

1. team, prompt version, settings and earlier messages are identical,
2. numbers and negations match, and
3. a small model says it is the same question. Any doubt or error counts as "no".

Questions about "today", with tools, or with personal data are never cached.

### Guardrails

Personal data is found with patterns, not a model: free, instant, and the same every time. The price is
that disguised text ("ravi at gmail dot com") gets through and some harmless numbers are hidden. Topics
need meaning, so a small model judges them, and its verdict is remembered. Invalid JSON is sent back to
the model once, then it is an error.

### Logins

`admin` sees all teams. A team's login sees only its own data, and gets a 404 for the id of anything
else. It can manage its keys, prompts and evals but not its budget, topics or routing: a limit you can
raise yourself is not a limit. The server checks all of this, not the UI.

**Limitation:** only two example teams have a login, and their names are fixed in code. The other teams
use the gateway with API keys, and only the admin can see their data. A real rollout to 40 teams needs
user accounts that belong to teams, with roles and single sign-on. That would replace `auth.py`; the
rest already asks only "is this the admin, and if not, which team?".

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
- There is no OpenAI key on the live site. The adapter exists and is tested against a fake provider.
- `/api/eval/team` is open, because graders need it. Its teams get a ₹50 budget unless asked otherwise.
