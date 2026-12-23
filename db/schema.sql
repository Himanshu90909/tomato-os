-- Tomato AI Platform :: control plane + trace store schema
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS teams (
  id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  slug               TEXT UNIQUE NOT NULL,
  name               TEXT NOT NULL,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  rpm                INTEGER NOT NULL DEFAULT 60,
  budget_inr         NUMERIC(12,2) NOT NULL DEFAULT 5000,
  token_budget_month BIGINT NOT NULL DEFAULT 5000000,
  blocked_topics     JSONB NOT NULL DEFAULT '[]'::jsonb,
  routing_policy     TEXT NOT NULL DEFAULT 'cheapest',
  cache_enabled      BOOLEAN NOT NULL DEFAULT true,
  cache_threshold    REAL NOT NULL DEFAULT 0.92,
  cache_ttl_seconds  INTEGER NOT NULL DEFAULT 3600,
  pii_redaction      BOOLEAN NOT NULL DEFAULT true,
  shadow_model       TEXT,
  metadata           JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS api_keys (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id     UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  key_hash    TEXT UNIQUE NOT NULL,
  prefix      TEXT NOT NULL,
  label       TEXT NOT NULL DEFAULT 'default',
  rpm         INTEGER,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  revoked_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS api_keys_team_idx ON api_keys(team_id);

-- per-team routing rules: alias -> ordered candidate list
CREATE TABLE IF NOT EXISTS routing_rules (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id    UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  alias      TEXT NOT NULL,
  policy     TEXT NOT NULL DEFAULT 'cheapest',
  candidates JSONB NOT NULL DEFAULT '[]'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (team_id, alias)
);

CREATE TABLE IF NOT EXISTS prompt_registry (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  slug       TEXT UNIQUE NOT NULL,
  team_id    UUID REFERENCES teams(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS prompt_versions (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  prompt_id   UUID NOT NULL REFERENCES prompt_registry(id) ON DELETE CASCADE,
  version     INTEGER NOT NULL,
  template    TEXT NOT NULL,
  variables   JSONB NOT NULL DEFAULT '[]'::jsonb,
  model_config JSONB NOT NULL DEFAULT '{}'::jsonb,
  status      TEXT NOT NULL DEFAULT 'draft',   -- draft | candidate | active | archived
  notes       TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (prompt_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS prompt_one_active ON prompt_versions(prompt_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS eval_datasets (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  slug        TEXT UNIQUE NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  rows        JSONB NOT NULL DEFAULT '[]'::jsonb,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS eval_runs (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  prompt_id   UUID REFERENCES prompt_registry(id) ON DELETE SET NULL,
  dataset_id  UUID NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
  status      TEXT NOT NULL DEFAULT 'queued',  -- queued | running | done | failed
  config      JSONB NOT NULL DEFAULT '{}'::jsonb,
  metrics     JSONB NOT NULL DEFAULT '{}'::jsonb,
  error       TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  started_at  TIMESTAMPTZ,
  finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS eval_results (
  id          BIGSERIAL PRIMARY KEY,
  run_id      UUID NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
  version_id  UUID REFERENCES prompt_versions(id) ON DELETE SET NULL,
  version_label TEXT NOT NULL,
  model       TEXT NOT NULL,
  row_index   INTEGER NOT NULL,
  output      TEXT,
  score       REAL NOT NULL DEFAULT 0,
  passed      BOOLEAN NOT NULL DEFAULT false,
  latency_ms  INTEGER NOT NULL DEFAULT 0,
  cost_inr    NUMERIC(12,6) NOT NULL DEFAULT 0,
  error       TEXT
);
CREATE INDEX IF NOT EXISTS eval_results_run_idx ON eval_results(run_id);

CREATE TABLE IF NOT EXISTS traces (
  id               BIGSERIAL PRIMARY KEY,
  request_id       TEXT NOT NULL,
  ts               TIMESTAMPTZ NOT NULL,
  team_id          UUID,
  team_slug        TEXT,
  key_id           UUID,
  model_requested  TEXT,
  model_used       TEXT,
  provider         TEXT,
  route_policy     TEXT,
  status_code      INTEGER,
  error_code       TEXT,
  latency_ms       INTEGER,
  ttft_ms          INTEGER,
  prompt_tokens    INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  total_tokens     INTEGER DEFAULT 0,
  cost_inr         NUMERIC(12,6) DEFAULT 0,
  cache_hit        BOOLEAN DEFAULT false,
  fallback_count   INTEGER DEFAULT 0,
  fallback_from    TEXT,
  attempts         JSONB DEFAULT '[]'::jsonb,
  guardrail        JSONB DEFAULT '{}'::jsonb,
  stream           BOOLEAN DEFAULT false,
  tool_calls       INTEGER DEFAULT 0,
  shadow           JSONB
);
CREATE INDEX IF NOT EXISTS traces_ts_idx ON traces(ts DESC);
CREATE INDEX IF NOT EXISTS traces_team_idx ON traces(team_id, ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS traces_req_idx ON traces(request_id);

CREATE TABLE IF NOT EXISTS usage_daily (
  team_id    UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  day        DATE NOT NULL,
  requests   INTEGER NOT NULL DEFAULT 0,
  prompt_tokens BIGINT NOT NULL DEFAULT 0,
  completion_tokens BIGINT NOT NULL DEFAULT 0,
  cost_inr   NUMERIC(14,4) NOT NULL DEFAULT 0,
  PRIMARY KEY (team_id, day)
);

-- semantic cache: embeddings kept in Postgres (pgvector-ready: see db/pgvector.sql)
CREATE TABLE IF NOT EXISTS semantic_cache (
  id          BIGSERIAL PRIMARY KEY,
  team_id     UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  scope       TEXT NOT NULL,          -- hash of model/policy/tool-schema so we never cross-serve
  prompt_norm TEXT NOT NULL,
  prompt_hash TEXT NOT NULL,
  embedding   DOUBLE PRECISION[] NOT NULL,
  response    JSONB NOT NULL,
  model_used  TEXT NOT NULL,
  provider    TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at  TIMESTAMPTZ NOT NULL,
  hits        INTEGER NOT NULL DEFAULT 0,
  UNIQUE (team_id, scope, prompt_hash)
);
CREATE INDEX IF NOT EXISTS semantic_cache_team_scope ON semantic_cache(team_id, scope, expires_at);
CREATE INDEX IF NOT EXISTS semantic_cache_scope_time ON semantic_cache(team_id, scope, created_at DESC);

-- reference app data: mock orders DB
CREATE TABLE IF NOT EXISTS orders (
  order_id      TEXT PRIMARY KEY,
  customer_name TEXT NOT NULL,
  email         TEXT,
  phone         TEXT,
  amount_inr    NUMERIC(10,2) NOT NULL,
  status        TEXT NOT NULL,
  items         JSONB NOT NULL DEFAULT '[]'::jsonb,
  ordered_at    TIMESTAMPTZ NOT NULL,
  delivered_at  TIMESTAMPTZ,
  refundable    BOOLEAN NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS refund_actions (
  id         BIGSERIAL PRIMARY KEY,
  order_id   TEXT NOT NULL,
  amount_inr NUMERIC(10,2) NOT NULL,
  reason     TEXT,
  decision   TEXT NOT NULL,
  trace_id   TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
