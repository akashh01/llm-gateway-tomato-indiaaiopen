-- Applied at every start, so each statement must be safe to run again.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name          text NOT NULL,
    policy        text NOT NULL DEFAULT 'cheapest',
    budget_inr    numeric CHECK (budget_inr >= 0),      -- per month, NULL = no limit
    budget_tokens bigint CHECK (budget_tokens >= 0),    -- per month, NULL = no limit
    blocked_topics text[] NOT NULL DEFAULT '{}',        -- matching requests are refused
    created_at    timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE teams
    ADD COLUMN IF NOT EXISTS cache_enabled   boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS cache_threshold double precision NOT NULL DEFAULT 0.78
        CHECK (cache_threshold BETWEEN 0 AND 1),       -- least similarity of a cache hit
    ADD COLUMN IF NOT EXISTS cache_ttl_s     integer NOT NULL DEFAULT 3600
        CHECK (cache_ttl_s >= 0),
    ADD COLUMN IF NOT EXISTS created_by      text NOT NULL DEFAULT 'admin';  -- admin, eval, system

-- The username that people of this team log in with. NULL = the team has no login.
ALTER TABLE teams ADD COLUMN IF NOT EXISTS login text;
CREATE UNIQUE INDEX IF NOT EXISTS teams_login ON teams (login);

CREATE TABLE IF NOT EXISTS api_keys (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id    uuid NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    key_hash   text NOT NULL UNIQUE,   -- the key itself is never stored
    hint       text NOT NULL,          -- its last characters, to tell keys apart
    rpm        integer CHECK (rpm >= 0),  -- NULL = no limit
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS api_keys_team ON api_keys (team_id);

-- One row per request that reached a team, including refused and failed ones.
-- No foreign keys: a trace must outlive its team, and must never fail to save.
CREATE TABLE IF NOT EXISTS traces (
    request_id        text PRIMARY KEY,
    created_at        timestamptz NOT NULL,
    month             text NOT NULL,       -- budget month, e.g. 2026-12
    team_id           uuid NOT NULL,
    key_id            uuid NOT NULL,
    requested_model   text NOT NULL,
    policy            text NOT NULL,
    provider          text,
    model             text,
    stream            boolean NOT NULL,
    status            integer NOT NULL,
    outcome           text NOT NULL,       -- ok, rate_limit_exceeded, disconnected, ...
    fallback          boolean NOT NULL,
    attempts          jsonb NOT NULL,      -- every model tried and how it ended
    prompt_tokens     integer NOT NULL,
    completion_tokens integer NOT NULL,
    total_tokens      integer NOT NULL,
    cost_inr          numeric NOT NULL,
    usage_estimated   boolean NOT NULL,    -- true when the provider never reported usage
    first_token_ms    integer,
    latency_ms        integer NOT NULL
);
CREATE INDEX IF NOT EXISTS traces_team_month ON traces (team_id, month);
CREATE INDEX IF NOT EXISTS traces_created ON traces (created_at);
-- NULL in rows saved before these columns existed.
ALTER TABLE traces
    ADD COLUMN IF NOT EXISTS redactions       jsonb,    -- personal data hidden, e.g. {"email": 1}
    ADD COLUMN IF NOT EXISTS output_repaired  boolean,  -- the JSON needed a second try
    ADD COLUMN IF NOT EXISTS cache            text,     -- hit, miss, or bypass
    ADD COLUMN IF NOT EXISTS cache_similarity real;     -- of a hit; 1 = the same text

-- Answers that can be reused. Requests with personal data never get here.
CREATE TABLE IF NOT EXISTS cache_entries (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id       uuid NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    context       text NOT NULL,      -- hash of everything but the question
    question_hash text NOT NULL,
    question      text NOT NULL,
    embedder      text,               -- vectors of different models cannot be compared
    embedding     vector(768),        -- NULL = found by its exact text only
    reply         jsonb NOT NULL,
    provider      text NOT NULL,
    model         text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (team_id, context, question_hash)
);
CREATE INDEX IF NOT EXISTS cache_entries_created ON cache_entries (created_at);

-- Keys the platform made for itself, e.g. for the refund agent. One per team and use.
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS label text;
CREATE UNIQUE INDEX IF NOT EXISTS api_keys_label ON api_keys (team_id, label);

ALTER TABLE traces
    ADD COLUMN IF NOT EXISTS prompt         text,     -- name in the registry
    ADD COLUMN IF NOT EXISTS prompt_version integer,
    ADD COLUMN IF NOT EXISTS run_id         text;     -- groups the requests of one conversation
-- The gateway's own questions to a small model. Their cost is part of cost_inr.
ALTER TABLE traces ADD COLUMN IF NOT EXISTS checks jsonb;
CREATE INDEX IF NOT EXISTS traces_run ON traces (run_id) WHERE run_id IS NOT NULL;

-- Prompt registry. Every prompt belongs to a team. A saved version never changes.
CREATE TABLE IF NOT EXISTS prompts (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id      uuid NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    name         text NOT NULL,
    live_version integer NOT NULL DEFAULT 1,
    live_since   timestamptz NOT NULL DEFAULT now(),
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (team_id, name)
);
CREATE TABLE IF NOT EXISTS prompt_versions (
    prompt_id  uuid NOT NULL REFERENCES prompts (id) ON DELETE CASCADE,
    version    integer NOT NULL,
    template   text NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt_id, version)
);

-- cases: [{"variables": {...}, "input": "...", "expected": "..."}]
CREATE TABLE IF NOT EXISTS datasets (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id    uuid NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    name       text NOT NULL,
    cases      jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (team_id, name)
);
CREATE TABLE IF NOT EXISTS eval_runs (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id      uuid NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    prompt       text NOT NULL,
    versions     integer[] NOT NULL,
    models       text[] NOT NULL,
    dataset      text NOT NULL,
    cases        jsonb NOT NULL,      -- a copy, so editing the dataset does not change old runs
    status       text NOT NULL DEFAULT 'queued',  -- queued, running, done, failed
    error        text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    heartbeat_at timestamptz,         -- a run whose worker went silent is picked up again
    finished_at  timestamptz
);
CREATE INDEX IF NOT EXISTS eval_runs_created ON eval_runs (created_at);
-- Cost, tokens and latency are not repeated here: they are in the request's trace.
CREATE TABLE IF NOT EXISTS eval_results (
    run_id     uuid NOT NULL REFERENCES eval_runs (id) ON DELETE CASCADE,
    version    integer NOT NULL,
    model      text NOT NULL,
    case_no    integer NOT NULL,
    answer     text,
    correct    boolean,               -- NULL = no answer to judge, see error
    error      text,
    request_id text,
    PRIMARY KEY (run_id, version, model, case_no)
);

-- The refund agent's mock orders. Ages are fixed, so that the demo never gets too old.
CREATE TABLE IF NOT EXISTS demo_orders (
    id                  text PRIMARY KEY,
    customer            text NOT NULL,
    item                text NOT NULL,
    total_inr           numeric NOT NULL,
    delivered_hours_ago integer,      -- NULL = still on its way
    refunded_inr        numeric,
    escalated           text          -- why it was passed to a person
);
