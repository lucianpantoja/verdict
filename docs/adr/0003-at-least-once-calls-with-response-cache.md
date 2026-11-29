# 0003. At-least-once calls, response cache with single-flight, provider idempotency when available

- Status: Proposed
- Date: 2026-11-29

## Context
Every provider call costs money. A worker can be killed after the provider has generated (and
billed) a response but before the response is stored. From the worker's side, "paid" and "not paid"
are then indistinguishable, so the task must be retried — the same trap as at-least-once webhook
delivery. Exactly-once billing is impossible without the provider's cooperation.

Separately, identical requests recur constantly: a resumed run, an unchanged baseline rerun in CI,
two experiments sharing a variant. Paying for those again is pure waste.

## Decision
We will execute calls **at least once** and make re-execution cheap or free:

1. **Response cache.** `cache_key = sha256(canonical_json({provider, model, model_revision, params,
   rendered_messages, sample_index}))`. Canonical JSON = sorted keys, no insignificant whitespace,
   normalized numbers. `sample_index` keeps repeated stochastic samples distinct and individually reusable.
2. **Single-flight.** Before calling, a task claims the key with `INSERT … ON CONFLICT DO NOTHING`
   (row state `in_progress`, fenced like a task lease). The winner calls the provider; tasks that
   find `in_progress` are deferred; tasks that find `completed` reuse the response at $0.
3. **Write-ahead of the response.** The response is committed to the cache immediately after it
   arrives, before scoring or completion, shrinking the "paid but unrecorded" window to one small write.
4. **Provider idempotency.** When a provider supports an idempotency key, the worker sends
   `Idempotency-Key: <cache_key>`. The mock provider supports it, to demonstrate the exactly-once case.

The guarantees we claim (and measure in proof P1):
- 0 lost tasks;
- 0 repeat purchases of a response that was recorded;
- duplicate spend ≤ calls in flight at crash time (counted by the mock's own billing ledger);
- 0 duplicate spend when the provider honors idempotency keys.

## Alternatives considered
- **Claim "exactly once"** — false against providers without idempotency keys; rejected on honesty.
- **At-most-once (mark done before calling)** — loses tasks on crashes, making paired results incomplete.
- **Cache keyed by prompt only** — collapses distinct samples and ignores params; wrong results.
- **No single-flight** — concurrent identical tasks (common at run start) pay N times.

## Consequences
- Re-running an unchanged experiment costs $0 and returns identical responses: "reproducible" in
  Verdict means *replay from cache*, since providers are not deterministic even at temperature 0.
- Cache invalidation is explicit: change anything in the key and it is a new entry; a model whose
  behavior changes behind the same name needs `model_revision` (documented limitation).
- The cache grows without bound in the MVP; retention is a later decision.
