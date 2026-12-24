-- Applied at every start, so each statement must be safe to run again.

CREATE TABLE IF NOT EXISTS teams (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name          text NOT NULL,
    policy        text NOT NULL DEFAULT 'cheapest',
    budget_inr    numeric CHECK (budget_inr >= 0),      -- per month, NULL = no limit
    budget_tokens bigint CHECK (budget_tokens >= 0),    -- per month, NULL = no limit
    blocked_topics text[] NOT NULL DEFAULT '{}',        -- stored now, enforced with guardrails
    created_at    timestamptz NOT NULL DEFAULT now()
);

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
