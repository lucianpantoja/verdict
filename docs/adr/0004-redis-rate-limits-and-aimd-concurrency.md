# 0004. Shared rate limits in Redis, AIMD concurrency per worker

- Status: Accepted
- Date: 2026-12-02

## Context
Provider limits (requests/min and tokens/min) apply to the **account**, shared by every worker.
They are partly unknown, change over time, and are expressed in tokens that are only known after the
response. A fixed concurrency is either too low (idle capacity) or too high (`429` storms that waste
time and, with retries, multiply load). `429` responses often carry `Retry-After`.

Limiter state is read and written on every call by every worker: hot, small and short-lived.

LLM latency is heavy-tailed: a long completion can take a minute on an idle provider, so slowness
alone is not evidence of overload.

## Decision
1. **Hard limits in Redis.** One token bucket per `(provider account, model)` for RPM and one for TPM,
   checked and debited atomically by a Lua script. TPM is debited with an estimate
   (`prompt_tokens + max_tokens`) and corrected with the actual usage after the response.
2. **Redis owns the clock.** The Lua script reads the time with `redis.call('TIME')`; workers never
   send their own timestamps. Clock skew between machines would otherwise create or destroy tokens.
   (Same rule as ADR 0002: whoever holds the shared state owns the clock.)
3. **`Retry-After` is global.** A `429` sets a pause key in Redis that every worker honors. A `429`
   does not consume the task's attempt budget: it is backpressure, not failure.
4. **AIMD concurrency per worker** and provider/model: `limit += 1/limit` per success,
   `limit *= β` (β ≈ 0.5–0.7, tuned in proof P2), clamped to `[1, max]`.
   - **Decrease signals are explicit overload only:** `429`, `503`, `529`. A timeout is retried with
     backoff like any transient failure but does **not** change the limit.
   - **At most one decrease per window.** After a decrease, further overload signals are ignored for
     a window of about one typical call duration (recent median latency): they come from requests
     sent before the decrease and describe the same episode. This is TCP's once-per-RTT rule.
   - The Redis buckets bound the aggregate; AIMD finds each worker's share by feedback.
5. **Redis unavailable** → each worker falls back to a conservative local limit (configured
   fraction of the account limit divided by the expected worker count); never to unlimited.

## Alternatives considered
- **Limiter state in Postgres** — row contention on every call from every worker; mixes hot,
  disposable state with the source of truth.
- **Global AIMD limit in Redis** — one shared number is closer to the true optimum but couples all
  workers to one feedback signal; per-worker AIMD over shared buckets is the classic TCP-like design
  and simpler to reason about. Revisit if P2 shows poor utilization with many workers.
- **Static concurrency per provider** — the baseline that P2 compares against.
- **A gateway (LiteLLM etc.) doing rate limiting** — out of scope; hides the mechanism.
- **Decrease on every `429`** — a burst of N simultaneous `429`s from one episode collapses the
  limit to 1, and the slow additive increase then leaves capacity idle for minutes.
- **Treat timeouts as congestion** — long answers would throttle the run, and a variant with longer
  outputs would slow down every other variant.

## Consequences
- Redis becomes required infrastructure (Compose locally, managed or container in deploy).
- Token estimation error makes TPM accounting approximate; reconciliation keeps it from drifting.
- The worker must track recent latency to size the decrease window.
- AIMD constants and the fallback need tuning; P2 publishes the utilization curves.
