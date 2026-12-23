# Architecture

## Service boundaries

```
client ──Bearer key──▶ gateway :8080 ──▶ provider adapters ──▶ Gemini / Pollinations / (any OpenAI-compatible)
                          │  │
                          │  └─(fire-and-forget)─▶ Redis Stream "tomato:traces"
                          │                                  │
                          │                            worker :8082 ──▶ Postgres (traces, usage_daily)
                          │                                  ├─ eval runner (BRPOP queue) ──▶ providers
                          │                                  ├─ shadow executor ──▶ candidate model
                          │                                  └─ cache purge
                          └─ reads team policy/key/budget (Redis cache, epoch-invalidated) ──▶ Postgres

control :8081 ── teams, keys, budgets, routing, prompts, datasets, evals, metrics, admin console
agent   :8083 ── refund agent; its only LLM access is HTTP to the gateway with the refunds team key
```

The hot path ends at the gateway. Nothing downstream (traces, dashboards, evals, shadow) can add latency:
the trace is handed to a bounded in-process queue and a background task writes it to Redis Streams.

## Request lifecycle (hot path)

1. Parse + validate body (`orjson`), assign `request_id`.
2. Auth: sha256 key → Redis lookup (`tomato:auth:<epoch>:<hash>`, 60 s) → Postgres on miss. 5 s in-process cache.
3. Limits: one Redis pipeline does the RPM sliding window (ZSET) and the token/₹ budget read.
4. Guardrails: PII redaction on messages, blocked-topic match. Decisions recorded, values never stored.
5. Cache: exact-hash probe, then (opt-in) embedding cosine over that team+scope's vectors.
6. Route: policy → ordered candidate list, filtered by capability, breaker state and chaos header.
7. Provider call with retry/backoff; fallback walks the chain until a provider produces output.
8. JSON-schema validation with one repair retry (buffered, so streaming requests with `response_format` still validate).
9. Accounting: provider-reported usage → pricing registry → Redis counters; trace enqueued; cache store; shadow enqueue.

## Data model (Postgres)

`organizations` → `teams` (policy, rpm, budgets, cache config, blocked topics, shadow model) → `api_keys`
(sha256 hash, prefix, expiry, revocation) · `routing_rules` · `provider_configs` · `prompts` → `prompt_versions`
(status: draft/candidate/active) · `prompt_audit` · `eval_datasets` → `eval_runs` → `eval_results` ·
`traces` (one row per request, attempts JSONB) · `usage_daily` · `semantic_cache` (vector as `double precision[]`) ·
`orders`, `refund_actions` · `audit_log`.

Vectors are stored as `double precision[]` and compared with a vectorised numpy matmul over a
64-row candidate window per scope. `db/pgvector.sql` documents the drop-in pgvector swap
(`vector(768)` + `ivfflat`); it is not used yet because the sandbox Postgres has no pgvector extension.

## Key decisions

* **Redis Streams, not Kafka/SQS.** One dependency, consumer groups, replayable, `MAXLEN` bounded.
  Kafka is the right choice at sustained >50k traces/s; documented as a swap point.
* **Breaker state in Redis, not process memory.** Four gateway workers must agree on provider health;
  a per-process breaker would let 3 workers keep hammering a dead provider.
* **Chaos is request-scoped.** It marks a provider failing for that request only, so a grader's test
  cannot poison production routing, and `CHATO_CHAOS_AFFECTS_BREAKER=1` opts into breaker pollution for drills.
* **Cache scope = (team, policy/model target, tools hash, response_format hash, temperature bucket, embedder).**
  Different model, tools or sampling settings can never read each other's entries.
* **Embeddings are opt-in on the hot path.** A provider embedding costs ~350 ms; the default cache tier
  uses an instant local hashing embedder, and `tomato.cache_embedder="gemini"` opts into true semantic
  matching (embedding cached in Redis so repeats stay fast).
* **Assumed prices are labelled.** Gemini 3.x preview pricing is not published; those rows carry
  `price_source="assumed_tier"` and the console labels cost as chargeback estimate vs list price.
