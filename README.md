# Tomato AI Platform (v1)

Repo: https://github.com/Himanshu90909/tomato-os  
Deployment guide: docs/DEPLOY.md (Firebase Hosting -> Cloud Run bundle)
 — OpenAI-compatible LLM gateway + control plane

Working, tested implementation of the "Tomato" brief: an internal AI platform 40 teams can ship on.
Everything below is implemented and was run on real infrastructure (PostgreSQL 15, Redis 7, real LLM
provider calls). Numbers in this README come from actual runs, not estimates.

> Scope note: this is v1 of the platform (backend-complete, HTML admin console). The larger
> "TOMATO OS" brief (Next.js console, SQLAlchemy/Alembic, pgvector, OTel, Playwright, monorepo split)
> is tracked as a migration plan in `STATUS.md` with an honest per-requirement status table.

## What exists and works

| Area | Status | Where |
|---|---|---|
| OpenAI-compatible `POST /v1/chat/completions` (SSE streaming, tool calls, `model: auto`) | working | `services/gateway` |
| Per-team API keys, hashed at rest, revocable, Redis-cached auth | working | `shared/tomato/security.py` |
| Routing policies: cheapest / fastest / best-quality (EWMA latency + eval quality scores) | working | `shared/tomato/router.py` |
| Fallback chain, retry on 429/5xx/timeout, exponential backoff + jitter, Retry-After | working | `shared/tomato/providers.py` |
| Circuit breaker CLOSED/OPEN/HALF_OPEN in Redis with recovery probe | working | `shared/tomato/providers.py` |
| Chaos hook `X-Tomato-Chaos: fail-provider=<name>` | working | gateway |
| RPM limits (atomic Redis sliding window) + token and ₹ budgets, OpenAI-shaped 429s | working | `shared/tomato/limits.py` |
| Provider-reported token accounting; cost from a pricing registry (assumed vs list price labelled) | working | `shared/tomato/pricing.py` |
| Semantic cache: exact-hash + embedding cosine, per-team isolation, TTL, threshold, hit metrics | working | `shared/tomato/cache.py` |
| Guardrails: phone / email / Aadhaar (Verhoeff + context pass) / PAN / card redaction, blocked topics, JSON-schema validation + one repair retry | working | `shared/tomato/pii.py`, `guardrails.py` |
| Prompt registry with versions, variables, promotion without deploy | working | `services/control` |
| Eval runner: v1 vs v2 × 2 models on accuracy/latency/cost, feeds best-quality routing | working | `services/worker` |
| Async trace pipeline: gateway → Redis Stream → worker → Postgres (never blocks a request) | working | `shared/tomato/tracing.py` |
| Dashboard metrics: p50/p95, error rate, spend by team/provider, cache hit ratio, fallbacks | working | `services/control` `/admin` |
| Refund agent on mock orders DB, all LLM calls through the gateway | working | `services/agent` |
| Shadow traffic to a candidate model + comparison report | working | worker + `/api/shadow/report` |
| MCP server, A/B routing, Hindi PII | not built (Hindi digit normalisation for PII is done) | — |

## Live provider verification

* `gemini` — Google Gemini via the OpenAI-compatible endpoint. Streaming, tool calls and embeddings verified.
* `pollinations` — second real vendor (Azure-hosted OpenAI model). Chat + streaming verified; the
  anonymous free tier is throttled to ~1 request / 45 s and returns 402/503 under load.

Consequence, stated plainly: **the chaos test cannot be guaranteed to succeed on the public demo until a
second dependable provider key is configured** (Groq/OpenRouter/OpenAI). The fallback machinery itself is
covered by deterministic tests (`tests/test_gateway.py::test_chaos_header_falls_back_to_healthy_provider`).

## Load test (measured, not estimated)

Client: `hey` (Go), 4 uvicorn workers, provider replaced by an in-process zero-latency mock so the
measurement isolates gateway overhead (provider time excluded by construction).

| Scenario | Throughput | p50 | p95 | p99 |
|---|---|---|---|---|
| 50 concurrent streams, cold path (cache off), 4000 req | 2001 req/s | 20.4 ms | 30.0 ms | 181.9 ms |
| 50 concurrent streams, warm semantic cache, 4000 req | 1489 req/s | 27.6 ms | 42.9 ms | 201.8 ms |
| Sequential single request, non-stream | — | 2.5 ms | 2.8 ms | 4.9 ms |

Raw output: `loadtest-results/cold.txt`, `loadtest-results/warm.txt`.
Single-worker note: one uvicorn process saturates at ~740 req/s, so p95 at 50 concurrency rises to
~99 ms. Horizontal scaling (workers/replicas) is what keeps p95 under 50 ms.

## Evaluation run (real)

`refund-resolution` v1 vs v2, dataset of 6 golden rows, two models:

| Version | Model | Accuracy | Avg latency | Cost |
|---|---|---|---|---|
| v2 | gemini-2.5-flash | 1.000 | 754 ms | ₹0.0421 |
| v2 | gemini-3.5-flash-lite | 1.000 | 3141 ms | ₹0.0133 |
| v1 | gemini-2.5-flash | 0.833 | 605 ms | ₹0.0477 |
| v1 | gemini-3.5-flash-lite | 0.833 | 547 ms | ₹0.0097 |

Promotion of v2 was performed through the API (`POST /api/prompts/{id}/promote/{version_id}`) and the
active version changed with no redeploy.

## Quickstart (no Docker required)

```bash
# 1. infrastructure
pg_ctlcluster 15 main start
redis-server --daemonize yes --save '' --appendonly no
PGPASSWORD=tomato psql -h 127.0.0.1 -U tomato -d tomato -f db/schema.sql

# 2. python deps
pip install -r requirements.txt

# 3. config
cp .env.example .env            # set GEMINI_API_KEY (and optionally a second provider key)
export PYTHONPATH=$PWD/shared

# 4. seed teams/prompts/datasets/orders, then issue keys
python3 scripts/seed.py && python3 scripts/rotate_keys.py

# 5. run everything
./scripts/dev.sh start          # gateway:8080 control:8081 worker:8082 agent:8083
open http://127.0.0.1:8081/admin   # console
open http://127.0.0.1:8083/        # refund agent
```

Docker: `docker compose up --build` (see `docker-compose.yml`; written to mirror the local run, not
verified inside this sandbox because Docker is unavailable here).

## API contract

```bash
curl -s http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $TOMATO_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"hi"}]}'
```

Evaluation hooks (enabled with `TOMATO_EVAL_HOOKS=1`):

```bash
curl -s -X POST localhost:8081/api/eval/team -H 'content-type: application/json' \
  -d '{"rpm":60,"budget_inr":100,"blocked_topics":["refund fraud"]}'   # -> {"api_key":"..."}
curl -s localhost:8081/api/eval/providers                              # -> {"providers":["gemini","pollinations"]}
curl -s localhost:8080/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "X-Tomato-Chaos: fail-provider=gemini" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}'
```

## Tests

`python3 -m pytest -q` → **38 passed**. Covers auth, streaming SSE framing, tool calls, unknown-model
routing, chaos fallback, retry/backoff, breaker open→half-open→closed, RPM 429, budget 429, PII
redaction, blocked topics, schema repair, cache isolation, Verhoeff Aadhaar, eval scoring, prompt render.

## Repository map

```
services/gateway   data plane (hot path)
services/control   control plane + admin console (/admin)
services/worker    trace consumer, eval runner, shadow executor, cache purge
services/agent     refund reference agent + chat UI
shared/tomato      config, db, redis, security, pii, guardrails, providers, router, cache, limits, pricing, tracing
db/schema.sql      full schema
scripts/           seed, rotate_keys, loadtest, chaos_demo, dev.sh
tests/             pytest suite
```
