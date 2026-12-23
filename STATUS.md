# Status vs. the TOMATO OS brief

Honest per-requirement table. "Working" means implemented and exercised on real Postgres/Redis/providers
in this sandbox. Nothing here is marked working because code merely exists.

## Milestones

| Milestone | Status |
|---|---|
| M1 Repo structure, Docker, database, auth, health | **partial** — database, auth, health, schema and `docker-compose.yml` exist; the brief's exact monorepo layout (`apps/web`, `packages/*`) is not adopted yet, and Docker could not be executed here (no Docker daemon) |
| M2 OpenAI-compatible gateway, two providers, streaming, tools, keys | **done for the contract**; second provider is a real vendor but its free tier is throttled |
| M3 Routing, fallback, retries, breaker, chaos | **done**, covered by tests |
| M4 Budgets, rate limits, usage accounting | **done**, covered by tests |
| M5 Semantic cache + guardrails | **done** (cache on `double precision[]` + numpy, not pgvector yet) |
| M6 Prompt registry + eval runner | **done**; real run produced v1 0.833 vs v2 1.000 |
| M7 Async traces + observability | **done** (pipeline, metrics API, console page) |
| M8 Enterprise web console (18 pages, Next.js/React/TS/Tailwind/shadcn/Recharts) | **not done** — current console is a single server-rendered HTML page hitting the same APIs |
| M9 Refund agent, load tests, docs, deployment | agent + load tests + docs **done**; public deployment **blocked** (needs hosting credentials) |

## Stack deltas against the brief

| Brief asks | Reality now | Plan |
|---|---|---|
| Next.js + React + TS + Tailwind + shadcn + Recharts console | vanilla HTML/JS console, dark UI, real APIs | build `apps/web` against the existing control API (all endpoints already exist) |
| SQLAlchemy + Alembic | asyncpg + `db/schema.sql` | introduce models + Alembic baseline; schema is already migration-shaped |
| pgvector | `double precision[]` + numpy cosine | `db/pgvector.sql` prepared; swap when the extension is available |
| OpenTelemetry | structured logs + `traces` table + `request_id` propagation | add OTel SDK + OTLP exporter around the existing trace model |
| Playwright | pytest + httpx | add Playwright against the console |
| Five services incl. separate trace/eval workers | gateway, control, worker (trace+eval+shadow), agent | split worker into trace-worker and eval-worker |
| MCP server, A/B routing | shadow traffic + comparison report done; MCP and A/B not built | next bonus block |
| Public repo + live URL | not published: sandbox GitHub tokens are invalid, no hosting credentials | needs owner OAuth for GitHub and a hosting target |

## Acceptance criteria not yet met

1. Public GitHub repository (needs owner GitHub OAuth approval).
2. Live deployment URL (needs a hosting account: Cloud Run/Render/Fly; multi-service needs a managed
   Postgres + Redis or a single-container bundle).
3. Chaos test guaranteed to succeed (needs one dependable second provider key).
4. Next.js console with the 18 named pages.
5. Playwright suite, OTel export, pgvector, Alembic.

Everything else in the acceptance list is implemented and verified locally.
