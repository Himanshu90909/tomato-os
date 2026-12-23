# Walkthrough answers

**Where does the hot path end?**
At the gateway's response write. Everything after it — trace persistence, usage aggregation, shadow
execution, eval runs, dashboard queries — happens in `services/worker` reading Redis Streams, or on demand
in the control plane. The gateway's only post-response work is a queue put (bounded, drop-with-counter if
full) and a Redis accounting pipeline. Proof: with the trace worker stopped the gateway keeps serving at the
same p95; traces accumulate in the stream and are persisted when the worker returns.

**How does the circuit breaker open and close?**
Per provider, in Redis (`tomato:cb:<provider>`): failures increment a counter with a 60 s window.
At `breaker_threshold` (5) consecutive failures the state flips to OPEN with `opened_at`. While OPEN, the
router skips that provider without calling it (the attempt is recorded as `breaker_open` in the trace) and
keeps walking the fallback chain. After `breaker_cooldown` (15 s) the next request is allowed as a single
HALF_OPEN probe; success resets the counter and closes the breaker, failure re-opens it and restarts the
cooldown. Non-retryable 4xx never touches the breaker. Test:
`tests/test_gateway.py::test_breaker_opens_then_closes` walks open → half-open → closed.

**How do you stop the cache from serving a wrong answer?**
Six gates, in order: (1) the scope key contains team, resolved model, a hash of the tool definitions,
a hash of `response_format`, the temperature bucket and the embedder name — so a different model, tool set
or sampling config is a different cache; (2) exact-hash entries are matched on the full normalised prompt,
never on a prefix; (3) semantic candidates are only considered above the team's cosine threshold
(default 0.92) inside that same scope; (4) streaming, tool-call responses, non-`stop` finish reasons and
temperature > 0.3 are never stored; (5) TTL bounds staleness; (6) any cache read/write failure fails open
(the request goes to the provider). Isolation test:
`tests/test_gateway.py::test_cache_is_team_isolated`.

**What breaks first at 10x traffic?**
Measured, in order: (1) a single uvicorn worker saturates around 740 req/s and p95 at 50 concurrency
degrades to ~99 ms — it is a one-core asyncio process, so the first fix is workers/replicas (4 workers →
2001 req/s, p95 30 ms); (2) Postgres connection pool: each request does one auth lookup and one cache
probe, so the pool becomes the second wall (raised 20 → 50 and it stopped queueing); (3) the semantic
cache read path: it pulls a 64-row candidate window per scope, which is why the candidate matrix is
memoised in-process for 2 s per scope; (4) Redis: 3 round trips per request — the rpm and budget checks
were merged into one pipeline and usage recording became fire-and-forget; (5) provider quotas, which is
what the breaker and fallback exist for. Beyond that, Kafka instead of Redis Streams for traces and
pgvector/ANN instead of the numpy matmul.
