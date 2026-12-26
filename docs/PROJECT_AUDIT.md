# Tomato AI Platform — Audit and Gap Report

Date: 2026-12-26
Scope: the existing repository at `github.com/Himanshu90909/tomato-os`, branch
`deploy-render` (what is live at https://tomato-os.onrender.com), plus a local run of
the full test suite.
Auditor stance: nothing below is inferred from a screen. Every "works" line was
executed, every "broken" line was observed failing.

---

## 1. What the codebase actually is

Python 3.11, FastAPI everywhere, Postgres 15 + pgvector, Redis Streams, Alembic,
Docker. 46 Python modules, ~7.6k lines. Four services plus an edge router:

| Process | Port | File | Responsibility |
|---|---|---|---|
| edge router | 8080 (public) | `infrastructure/cloudrun/edge.py` | routes `/v1/*` → gateway, `/agent*` → refund agent, everything else → control plane |
| gateway (data plane) | 8080 internal | `services/gateway/main.py` (498 L) | OpenAI-compatible API, auth, routing, fallback, cache, guardrails, usage |
| control plane | 8081 | `services/control-plane/main.py` (565 L) + `iam_routes.py` (26 KB) | teams, keys, budgets, providers, prompts, evals, metrics, traces, admin UI |
| trace worker | 8082 | `services/trace-worker/main.py` (442 L) | Redis Stream consumer → traces, shadow traffic, eval runner |
| refund agent | 8083 | `services/refund-agent/main.py` (304 L) | reference application on top of the gateway |

Shared library `packages/shared/tomato/`: `providers.py` (546 L, adapters + SSE relay),
`router.py` (261 L, strategy selection + breaker + retry), `cache.py` (204 L, exact +
pgvector semantic), `limits.py` (157 L, RPM + budget), `pii.py` (167 L, redaction),
`guardrails.py` (92 L), `models.py` (151 L, catalog + pricing), `pricing.py`,
`config.py` (224 L), `tracing.py`, `security.py`, `iam/*` (crypto, rbac, sessions,
audit), `orm/models.py`.

Database: 22 tables via three Alembic revisions (`0001` baseline, `0002` identity +
pgvector, `0003` default org). No destructive recreation; migrations are additive.

## 2. Executed baseline (evidence, not claims)

Local run, real Postgres 15 + pgvector and real Redis, `alembic upgrade head` applied:

```
83 passed, 1 skipped in 20.05s
```

Covered by those tests: gateway auth, OpenAI request/response shape, SSE streaming,
tool calling passthrough, two-provider routing with chaos fallback, circuit-breaker
transitions, RPM limits, budget rejection, token accounting, cache scope isolation,
PII redaction (incl. Devanagari digits, Aadhaar Verhoeff, PAN), JSON-schema repair,
prompt versioning/promotion, eval scoring, async trace pipeline (rollback, reclaim),
refund agent, concurrent requests.

Live instance (Render, single container, lite profile):

| Check | Result |
|---|---|
| `GET /healthz` | 200 `{"status":"ok","service":"control","eval_hooks":true}` |
| `GET /admin` | 200, real console shell |
| `POST /api/eval/team` | 200, issues `tk_eval-…` key |
| `GET /v1/models` | 200, lists only `openai-fast` (pollinations) |
| `GET /v1/providers` | 200, breaker state visible |
| `POST /v1/chat/completions` | **502** `provider_http_error` — pollinations free tier: "100 replies a day per network" |

So: the control plane and gateway are genuinely running; the one thing that cannot work
in production today is inference, because no paid provider key exists on the instance.

## 3. Gap matrix against M1–M8

Legend: **OK** = implemented and covered by a passing test. **PARTIAL** = code exists,
mandatory sub-requirement missing. **MISSING** = absent. **BLOCKED** = code complete but
cannot be exercised without a credential.

### M1 — OpenAI-compatible gateway — PARTIAL (BLOCKED on keys)
- OK: `POST /v1/chat/completions`, `GET /v1/models`, bearer auth, OpenAI shapes, SSE,
  tool calling, roles, usage reporting, per-team keys, `model:"auto"`, structured errors.
- OK: adapters are real, server-side, separate interfaces (`openai_compat`,
  `anthropic`, `mock`), never simulated in prod (`mock` only when `TOMATO_MOCK_PROVIDER=1`).
- PARTIAL: `openai` and `gemini` provider specs exist in `config.py` (Gemini through
  Google's OpenAI-compatible endpoint), but neither is validated against the real API —
  no `OPENAI_API_KEY` / `GEMINI_API_KEY` on the instance, and no dedicated Gemini-native
  adapter (tools + system-instruction mapping are not exercised on that path).

### M2 — Self-healing reliability engine — OK
- OK: cheapest / fastest / best-quality strategies; health monitoring; 429, 5xx, timeout
  and connection-error classification; exponential backoff + jitter; retry budget;
  request deadline; breaker CLOSED/OPEN/HALF_OPEN with probes; recovery.
- OK: streaming fallback only before first token; after content is emitted the stream is
  terminated with an explicit error event and the trace keeps the failed attempt.
- Note: latency/quality inputs are measured from real traffic and eval scores; with no
  key, "fastest" has no samples to rank, so live behaviour is untested end to end.

### M3 — Budgets and rate limits — PARTIAL
- OK: per-key RPM in Redis, per-team INR + token budget, usage ledger rows with
  provider/model/tokens/pricing version/INR/source/request id, 429 with `Retry-After`.
- **MISSING: budget reservations and atomic enforcement.** `limits.check_budget()` reads
  the daily rollup, then the request runs, then `record_usage()` writes. N concurrent
  requests all pass the same check and can collectively overspend. The spec explicitly
  requires reservations + reconciliation.

### M4 — Semantic cache — PARTIAL
- OK: exact + pgvector semantic layers, configurable threshold/TTL, team isolation
  (`team_id` in scope), model/policy/tools/response_format in the scope hash, hit-rate
  counters, TTL purge.
- PARTIAL: only `temperature`/`response_format` gate cacheability. No explicit exclusion
  for transactional/tool-execution/refund requests beyond that, and no prompt-version
  dimension in the scope key.

### M5 — Guardrails — PARTIAL
- OK: PII detection/redaction (phone, email, Aadhaar with checksum, PAN, Devanagari
  digits), reversible mapping so provider output is rehydrated, redaction applied to tool
  arguments, no raw PII in traces, blocked topics, JSON-Schema validation + one repair
  retry.
- **MISSING: prompt-injection detection** and tool-permission enforcement as first-class
  checks (tool calls are passed through without an allow-list).

### M6 — Prompt registry and evaluations — PARTIAL
- OK: versioned prompts, variables/templates, active vs candidate, datasets, background
  eval runs on the worker, per-version/model accuracy + latency + cost, promotion and
  rollback, promotion thresholds.
- PARTIAL: groundedness, tool-call correctness and safety are not scored; the
  "v1 vs v2 × model A vs model B" report exists as accuracy/latency/cost only.

### M7 — Async observability — PARTIAL
- OK: non-blocking publish to Redis Streams, consumer group, dead-letter, stale-claim
  reclaim, trace persistence with request/trace/team/provider/attempts/fallback/cache/
  tokens/INR/overhead/provider latency/status, p50/p95, error rate, provider health,
  fallback rate, spend by team, tokens, cache hit rate. Inference continues if the
  pipeline is down (fire-and-forget publish, tested).
- **MISSING: incidents** (table, classification, RCA, UI) and **queue-lag metric**.

### M8 — Refund resolution agent — PARTIAL
- OK: real gateway-only LLM calls, mock orders table, policy check, idempotent refund
  execution with unique request id, ownership check, human approval for amounts above
  threshold, traces visible in the same trace store.
- **MISSING three of seven required tools**: `get_customer`,
  `check_refund_eligibility`, `request_refund_approval`, `get_refund_status`
  (today folded into `check_refund_policy` and `issue_refund`).

### Frontend — PARTIAL
- OK: console is fully API-driven (no hardcoded metrics), has overview, providers,
  teams/keys, traces, prompts, evals, cache, shadow report, loading and error states.
- **MISSING sections** from the required 13: AI Router, Budgets & Usage, Guardrails,
  Incidents, Refund Agent, Settings.

### Performance / load — PARTIAL
- `tests/load/loadtest.py` exists (asyncio + httpx, p50/p95/p99, streams, failures,
  budget enforcement) but **no committed report**, and it has never been run against the
  two-provider path (no keys).

## 4. Security weaknesses (ranked)

1. **No provider credentials on the live instance** — inference is dead; the platform
   advertises models it cannot serve.
2. **Admin surface relies on `ADMIN_TOKEN` being set.** If the env var is empty the
   legacy APIs are open. It must fail closed in production, not open.
3. **Chaos hook** is correctly gated by `TOMATO_EVAL_HOOKS=1` and never mutates breaker
   state, but on the live instance the flag is ON, so any caller can force provider
   failures. It should be off outside grading windows.
4. **Budget overspend** (see M3) is a financial-control weakness, not just a bug.
5. **Tool calls are not allow-listed** — a prompt-injected model can emit any tool name
   and the refund agent will try to execute it.
6. Ephemeral Postgres on the free instance: data (teams, keys, traces, ledger) is lost on
   every restart, and the free instance sleeps after 15 minutes.

## 5. Deployment issues

- Single container, ephemeral `/data`; no managed Postgres/Redis → acceptable for a demo
  instance, unacceptable as the "production" claim in the brief.
- `TOMATO_LITE=1` runs gateway + control + edge only; the trace worker is not running on
  the live instance, so traces are published to Redis but never persisted there. Live
  "Traces" would be empty. This is the single biggest live/runtime gap.
- No readiness probe distinct from liveness on the free instance path.
- Environment template exists (`.env.example`) but is missing the two provider keys as
  first-class required vars.

## 6. Recommended implementation order

Ordered by (mandatory-ness × risk of a false claim), not by effort:

1. **Worker in the lite profile** — persist traces live; without it M7 is unproven on the
   instance. Small, high value.
2. **Provider keys + real two-provider validation** (`OPENAI_API_KEY`, `GEMINI_API_KEY`)
   — turns M1/M2 from "tested with a fake" into "tested against the providers".
3. **M3 budget reservations** — atomic reserve → reconcile; kills the overspend hole.
4. **M8 missing tools + approval state machine** — `get_customer`,
   `check_refund_eligibility`, `request_refund_approval`, `get_refund_status`, with a
   `refund_approvals` table and idempotency on the request id.
5. **M5 injection detection + tool allow-list** — pattern/heuristic detector before the
   provider call, allow-list enforcement in the agent loop.
6. **M7 incidents + queue lag** — `incidents` table, classifier on the worker, API + UI.
7. **M4 cache exclusions + prompt-version scope.**
8. **Frontend sections** — AI Router, Budgets, Guardrails, Incidents, Refund Agent,
   Settings, all bound to the endpoints added above.
9. **M6 richer eval scorers** (groundedness, tool correctness, safety).
10. **Load report** against the live two-provider path, committed under `docs/`.

Each step lands with its own test; nothing is reported as done without a green test and,
where it touches the instance, a live check.

## 7. What must not be broken while fixing the above

- The exact eval contracts: `POST /api/eval/team` → `{"api_key": …}`,
  `GET /api/eval/providers` → `{"providers": [...]}`, `X-Tomato-Chaos: fail-provider=<name>`,
  gated by `TOMATO_EVAL_HOOKS=1`.
- Gateway hot path stays independent of the trace/eval pipeline.
- Existing migrations stay additive; no table drops, no data reset.
- The console keeps its visual identity and stays API-driven.

---

## 8. Status updates after this audit

### M3 budget reservations — FIXED (2026-12-26)
`limits.reserve()` replaces the read-then-write gate with one Lua script: it sweeps expired
holds, applies the sliding-window RPM check, and admits the request only if
`used + in-flight holds + this request` fits both the token and the INR budget. The hold is
taken before dispatch and turned into real usage by `limits.reconcile()` in every terminal
path (success, provider failure, pre-flight rejection, client disconnect). A hold left
behind by a crashed process is swept after `HOLD_TTL_MS`.

Evidence: `tests/integration/test_budget_reservations.py` — 20 concurrent requests against
a budget that fits 5 now admit exactly 5, and the ledger never exceeds the cap. Full suite:
88 passed, 1 skipped.

Still open on M3: the ledger row is written by the trace worker; the reservation itself
lives in Redis, so a Redis restart forgets in-flight holds (the ledger in Postgres is
unaffected).
