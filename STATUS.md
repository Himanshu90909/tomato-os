# Status vs. the TOMATO OS brief

Honest, per-requirement. "Verified" means exercised against real PostgreSQL 16 (+pgvector 0.6.2) and a real
Redis in the authoring sandbox, with the test or measurement named. Nothing is marked done because code exists.

## Milestone 2 (partial): second provider + per-org credentials  (latest commit)

| Item | State | Evidence |
|---|---|---|
| Second reliable provider | done | Groq: `openai/gpt-oss-20b` and `openai/gpt-oss-120b` each answered a real chat call (`scripts/verify_providers.py`). The old catalog ids (`llama-3.3-70b-versatile`, `llama-3.1-8b-instant`) returned `model_not_found` for the available key and were removed. Gemini (3 of 4 models) and Pollinations re-verified live; `gemini-3.1-pro-preview` returned 429 (quota) |
| Per-org provider credentials used by the gateway | done | `tests/integration/test_org_credentials.py`: org key + custom `base_url` reach the upstream request; two orgs and 20 concurrent mixed-org requests never see each other's key (ContextVar); rotation and disable take effect; undecryptable ciphertext is skipped, not fatal; keys never in `repr`, API output or response. **Live test**: real Groq call through the gateway with the platform env key removed, so only the encrypted org credential could have worked. Mutation-checked: removing the gateway wiring fails 7/9, adding a cross-request key leak fails 4/9 |
| Org credential resolution order | done | org credential (label `default` first) > platform env key. Cache TTL 5 s (`TOMATO_ORG_CRED_TTL_S`), so a rotation or disable in another process takes at most that long |
| Anthropic / OpenAI adapters with real keys | **not verified** | no key for either in this sandbox. `GROQ_API_KEY` is invalid; `OPENROUTER_API_KEY` is rejected (401), so OpenRouter is not in the catalog |
| Groq key selection | note | catalog reads the key from env var named by `GROQ_KEY_ENV` (default `GROQ_API_KEY`); here the working key is `GROQ_API_KEY_2` |

Test totals now: **84 passing** (75 + 9), real Postgres 16.2 + pgvector 0.6.2 and Redis. Docker is still unverified.

## Milestone 1: repository, database, authentication, service health

| Item | State | Evidence |
|---|---|---|
| Monorepo layout (`apps/ services/ packages/ infrastructure/ tests/`) | done | all 4 services boot via `scripts/dev.sh` and answer `/healthz` |
| SQLAlchemy models = single source of truth | done | `alembic check` reports **no drift** (enforced by `test_models_match_migrations`) |
| Alembic migrations 0001 (v1 baseline) → 0003 | done | verified: upgrade on a v1 DB **with data** (teams adopted into a default org), fresh DB, downgrade→upgrade round trip |
| pgvector extension + HNSW cosine index (`semantic_cache_v2`) | schema done | table/index created by migration; **cache code still uses the v1 table**, switching it is Milestone 5 |
| Organizations, users, memberships, sessions | done | 30 tests in `tests/integration/test_iam.py` |
| RBAC: org roles (owner>admin>member>viewer) + team roles (lead>developer>viewer) | done | full matrix test, role change & member removal apply to an existing session immediately |
| Tenant isolation | done | cross-org access returns 404 on every team/key/member/provider/audit route; foreign users can't be attached to a team |
| Scrypt password hashing, 5-strike lockout, no account enumeration | done | tests |
| API keys: hashed at rest, revocable, **expiry** | done | raw key never stored/listed/audited (tests) |
| Revocation latency at the gateway | done, **measured** | live multi-process: revoked key rejected in **0.26 to 0.51 s** (budget `TOMATO_AUTH_EPOCH_POLL_S=0.5`) |
| Provider credential encryption (Fernet, rotation via MultiFernet, prod refuses dev key) | done | plaintext **and ciphertext** never returned by any API (a mutation test caught a ciphertext leak the first version of the test missed) |
| Append-only audit log (DB trigger blocks UPDATE/DELETE) incl. denied attempts; secrets/PII scrubbed | done | tests |
| Legacy v1 `/api/*` was **unauthenticated**; now default-deny (session admin/owner or `ADMIN_TOKEN`) | fixed | 10 endpoints asserted 401 |
| Spec hooks `POST /api/eval/team`, `GET /api/eval/providers` | still working, still public by design (env-gated) | test |
| Trace worker: ack-on-success, bounded retries, dead-letter stream, crashed-consumer reclaim, atomic trace+usage | fixed (pre-existing defects) | 7 tests; two were mutation-checked against the old behaviour |
| Provider credentials are **stored** but the gateway does not **use** them yet (still platform env keys) | **not done** | wiring per-org credentials into provider adapters is Milestone 2 |
| Docker | **UNVERIFIED** | `docker-compose.yml` and both Dockerfiles were updated (migrate job, pgvector image) but **there is no Docker daemon in the authoring sandbox, so none of it has been built or run**. The compose YAML parses; that is all that was checked |

Test totals: **75 passing** (38 v1 + 30 IAM + 7 pipeline), all on real Postgres/Redis, no storage fakes.

Defects found and fixed while doing M1 (kept here because they were real):
1. v1 control-plane GET/POST endpoints had no authentication at all.
2. Trace worker acked events in a `finally`, so any transient DB error **silently lost traces**.
3. Trace insert and usage roll-up were not transactional: a failed roll-up was never retried (usage under-counted).
4. Gateway key cache ignored the invalidation epoch and never evicted negatives: revoked keys kept working (the
   first version of my own tests cleared the cache manually and so hid this; they no longer do).

## Remaining milestones (not started unless stated)

| Milestone | State |
|---|---|
| M2 gateway contract, two real providers, streaming, tools, per-org credentials | two real providers (Gemini, Groq) + per-org credentials done (see above); live streaming/tool-call check on Groq and a third provider still pending |
| M3 routing / fallback / breakers / chaos | implemented in v1, tested with mock providers; live two-provider chaos not yet shown |
| M4 budgets, rate limits, accounting | implemented in v1, tested; daily budget columns added in 0002 but not enforced yet |
| M5 semantic cache (pgvector) + guardrails | guardrails done in v1; cache migration to pgvector pending |
| M6 prompt registry + eval runner | implemented in v1 (real run: v1 0.833 vs v2 1.000) |
| M7 async traces + observability | pipeline hardened in M1; OpenTelemetry not started |
| M8 Next.js console (18 pages) | **not started** (current console is the legacy single HTML page) |
| M9 refund agent, load tests, docs, deployment | agent + load test exist from v1; **no public deployment, no live URL yet** |
