# 0004. Shared rate limits in Redis, AIMD concurrency per worker

- Status: Proposed
- Date: 2026-11-29

## Context
Provider limits (requests/min and tokens/min) apply to the **account**, shared by every worker.
They are partly unknown, change over time, and are expressed in tokens that are only known after the
response. A fixed concurrency is either too low (idle capacity) or too high (`429` storms that waste
time and, with retries, multiply load). `429` responses often carry `Retry-After`.

Limiter state is read and written on every call by every worker: hot, small and short-lived.

## Decision
1. **Hard limits in Redis.** One token bucket per `(provider account, model)` for RPM and one for TPM,
   checked and debited atomically by a Lua script. TPM is debited with an estimate
   (`prompt_tokens + max_tokens`) and corrected with the actual usage after the response.
2. **`Retry-After` is global.** A `429` sets a pause key in Redis that every worker honors. A `429`
   does not consume the task's attempt budget: it is backpressure, not failure.
3. **AIMD concurrency per worker** and provider/model: `limit += 1/limit` per success,
   `limit *= β` (β ≈ 0.5–0.7, tuned in proof P2) on `429` or timeout, clamped to `[1, max]`.
   The Redis buckets bound the aggregate; AIMD finds each worker's share by feedback.
4. **Redis unavailable** → each worker falls back to a conservative local limit (configured
   fraction of the account limit divided by the expected worker count); never to unlimited.

## Alternatives considered
- **Limiter state in Postgres** — row contention on every call from every worker; mixes hot,
  disposable state with the source of truth.
- **Global AIMD limit in Redis** — one shared number is closer to the true optimum but couples all
  workers to one feedback signal; per-worker AIMD over shared buckets is the classic TCP-like design
  and simpler to reason about. Revisit if P2 shows poor utilization with many workers.
- **Static concurrency per provider** — the baseline that P2 compares against.
- **A gateway (LiteLLM etc.) doing rate limiting** — out of scope; hides the mechanism.

## Consequences
- Redis becomes required infrastructure (Compose locally, managed or container in deploy).
- Token estimation error makes TPM accounting approximate; reconciliation keeps it from drifting.
- AIMD constants and the fallback need tuning; P2 publishes the utilization curves.
