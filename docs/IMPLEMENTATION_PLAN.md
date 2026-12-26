# Implementation Plan (file-level)

Derived from `docs/PROJECT_AUDIT.md`. Each item lists the files it touches and the test
that proves it. Order is the order of execution.

---

## P1 — Persist traces on the live instance (M7 gap, highest risk of a false claim)

Problem: `TOMATO_LITE=1` starts gateway + control + edge only, so the trace worker never
runs on Render; Redis Streams fills and nothing is persisted.

- `deploy/render/supervisord-lite.conf`: add the `worker` program
  (`python -m uvicorn services.trace-worker.main:app` on `WORKER_PORT`), `autostart=true`,
  `startretries=10`, log to stdout so Render captures it.
- `packages/shared/tomato/config.py`: add `trace_inline_fallback` (bool) so that if the
  worker is absent the gateway persists the trace synchronously as a last resort.
- `services/gateway/main.py`: on publish failure, call `tracing.persist_inline()`.
- Test: `tests/integration/test_trace_pipeline.py::test_lite_profile_persists_traces`
  (boots with `TOMATO_LITE=1`, posts a completion, asserts a `traces` row exists).

## P2 — Real two-provider validation (M1)

- `.env.example`: `OPENAI_API_KEY`, `GEMINI_API_KEY` as first-class required entries with
  a comment that `TOMATO_MOCK_PROVIDER` is dev-only.
- `packages/shared/tomato/providers.py`: add `_gemini_native_payload()` /
  `_gemini_to_openai()` behind `adapter == "gemini_native"` so Gemini tool calls and
  system instructions are mapped explicitly instead of relying on Google's compat layer.
- `scripts/verify_providers.py`: extend to run one non-stream + one stream + one tool call
  per configured provider and print a real pass/fail table.
- Test: `tests/integration/test_two_providers.py::test_router_uses_gemini_when_openai_fails`
  with a local fake HTTP server that mimics each provider's wire format (no credentials
  needed in CI), plus a skipped-by-default live test gated on the env keys.

## P3 — Atomic budget reservations (M3)

- `infrastructure/postgres/migrations/versions/0004_budget_reservations.py`:
  `budget_reservations(id, team_id, request_id unique, tokens_reserved, inr_reserved,
  state, created_at, expires_at)` + index on `(team_id, state)`.
- `packages/shared/tomato/limits.py`:
  - `reserve(team_id, request_id, projected_tokens, projected_inr)` — one
    `INSERT … SELECT … WHERE (spend + reserved + new) <= budget` statement, returns
    `None` when the budget would be exceeded (single-statement check-and-write, no
    read-then-write race).
  - `reconcile(team_id, request_id, actual_tokens, actual_inr)` — converts the
    reservation into a ledger row in the same transaction.
  - `release(request_id)` — on failure/timeout.
- `services/gateway/main.py`: reserve before dispatch, reconcile in `finally`, release on
  pre-flight rejection.
- Test: `tests/integration/test_budget_reservations.py::test_concurrent_requests_cannot_overspend`
  (20 concurrent requests against a budget that fits 5; asserts exactly 5 succeed and the
  ledger total never exceeds the cap).

## P4 — Refund agent: the missing four tools (M8)

- `infrastructure/postgres/migrations/versions/0005_refund_workflow.py`:
  `customers(id, name, email, risk_flags)`, `refund_approvals(id, order_id, request_id
  unique, amount_inr, status, requested_by, decided_by, reason, created_at, decided_at)`,
  plus `orders.customer_id` FK.
- `services/refund-agent/tools.py` (new, extracted from `main.py`):
  `get_order`, `get_customer`, `check_refund_policy`, `check_refund_eligibility`,
  `request_refund_approval`, `execute_refund`, `get_refund_status` — each with its own
  authorization check; `execute_refund` refuses unless an approval row is `approved` for
  that exact `request_id` and the order's owner matches the caller.
- `services/refund-agent/main.py`: agent loop with a **tool allow-list** (only the seven
  names above), max tool rounds, idempotency on `request_id`.
- `services/control-plane/main.py`: `GET /api/refunds/approvals`,
  `POST /api/refunds/approvals/{id}/decide` for the human gate.
- Tests: `tests/integration/test_refund_agent.py` — seven-tool happy path, double-execute
  is a no-op, unapproved execution refused, cross-customer execution refused.

## P5 — Guardrails: injection detection + tool permission (M5)

- `packages/shared/tomato/injection.py` (new): heuristic detector (instruction-override
  patterns, "ignore previous", role-play escalation, tool-name smuggling, base64/unicode
  obfuscation), returns `{score, reasons}`; configurable block threshold.
- `packages/shared/tomato/toolperms.py` (new): per-request allow-list, denies unknown
  tool names and any tool the team's policy does not include.
- `services/gateway/main.py`: run the detector before dispatch (block with 400
  `injection_detected`), enforce the allow-list on `tools[]` and on tool calls returned by
  providers.
- Tests: `tests/unit/test_injection.py`, `tests/integration/test_tool_permissions.py`.

## P6 — Incidents + queue lag (M7)

- Migration `0006_incidents.py`: `incidents(id, kind, severity, provider, title, detail,
  root_cause, status, opened_at, resolved_at)`.
- `services/trace-worker/main.py`: classify on rollup (breaker opened, error-rate spike,
  p95 regression, fallback storm, queue lag) and upsert incidents; expose
  `queue_lag_ms` from `XLEN`/`XINFO GROUPS`.
- `services/control-plane/main.py`: `GET /api/incidents`, `GET /api/incidents/{id}`,
  `POST /api/incidents/{id}/resolve`, `GET /api/metrics/queue`.
- Test: `tests/integration/test_incidents.py::test_breaker_open_creates_incident`.

## P7 — Cache exclusions and prompt-version scope (M4)

- `packages/shared/tomato/cache.py`: add `non_cacheable_reason()` covering
  tool-calling requests, transactional intents (refund/execute/payment keywords),
  time-sensitive prompts, and any request carrying a tool result; include
  `prompt_version` in `scope_id`.
- Test: `tests/unit/test_cache_rules.py`.

## P8 — Frontend sections (13 required)

- `apps/docs/legacy-console/index.html`: add a left nav with the 13 sections, each bound
  to the API (no literals): AI Router (`/api/teams/{id}/routing`), Budgets & Usage
  (`/api/teams/{id}/usage`), Guardrails (`/api/guardrails/stats`), Incidents
  (`/api/incidents`), Refund Agent (`/agent/api/orders`, `/api/refunds/approvals`),
  Settings (`/api/settings`).
- `services/control-plane/main.py`: the three new read endpoints above, plus
  `GET /api/guardrails/stats` (blocked topics, redaction counts from traces).
- Test: `tests/integration/test_console_endpoints.py` (every section's endpoint returns
  200 with a real shape).

## P9 — Eval scorers (M6)

- `services/trace-worker/main.py`: add `groundedness` (reference-answer token overlap +
  judge-less rubric), `tool_correctness` (expected tool sequence match), `safety`
  (blocked-topic and PII leakage). Report includes all six metrics.
- Test: `tests/unit/test_eval_scorers.py`.

## P10 — Load report

- `tests/load/loadtest.py`: add `--providers` and `--budget-cap` modes.
- `docs/LOAD_REPORT.md`: real numbers from a run, with the command line and the hardware
  it ran on. No estimates.

---

## Definition of done for this project

- Every M1–M8 mandatory line above is either green in the suite or explicitly documented
  as blocked on a credential the owner has not supplied, with the exact env var named.
- `docs/PROJECT_AUDIT.md` updated to reflect the post-fix state.
- Live instance runs the worker and serves a real completion from at least one real
  provider.
