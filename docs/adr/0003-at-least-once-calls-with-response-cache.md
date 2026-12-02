# 0003. At-least-once calls, response cache with single-flight, provider idempotency when available

- Status: Accepted
- Date: 2026-12-02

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
   UTF-8, non-finite numbers rejected. `sample_index` keeps repeated stochastic samples distinct and
   individually reusable.
2. **Key from validated data only.** The key is computed from the request *after* Pydantic validation
   (types coerced, defaults filled), never from the raw experiment file. `temperature: 1` and
   `temperature: 1.0`, or an omitted parameter and its default, must produce the same key.
3. **What is cached.** Every **model response** is cached, including refusals, wrong answers and
   unparsable output: it is a legitimate outcome of that variant (DESIGN §6.6), and asking again
   until it changes would bias the results. **Infrastructure failures** (`429`, `5xx`, timeouts,
   dropped connections) are never cached.
4. **Single-flight.** Before calling, a task claims the key with `INSERT … ON CONFLICT DO NOTHING`,
   creating a row in state `in_progress` that records the owner's `(task_id, claim_count)`. The
   winner calls the provider; tasks that find `completed` reuse the response at $0; tasks that find
   `in_progress` check the owner: if that task is still `in_flight` with that `claim_count` and an
   unexpired lease, they are deferred (without consuming an attempt); otherwise the reservation is
   stale and they take it over with a conditional update. The task lease of ADR 0002 is reused; there
   is no second lease or heartbeat for cache rows.
5. **Write-ahead of the response.** The response is committed to the cache immediately after it
   arrives, before scoring or completion, shrinking the "paid but unrecorded" window to one small write.
6. **Provider idempotency.** When a provider supports an idempotency key, the worker sends
   `Idempotency-Key: <cache_key>`. To our knowledge, mainstream LLM providers do not offer this for
   generation today (to be re-checked against their docs when adapters are written). The **mock
   provider implements it to demonstrate** that exactly-once billing requires provider-side
   deduplication; it is a demonstration, not a production capability. The mock stores only
   successful responses under a key: a retry after a `5xx` is processed again, not replayed as an error.

The guarantees we claim (and measure in proof P1):
- 0 lost tasks;
- 0 repeat purchases of a response that was recorded;
- with real providers: duplicate spend ≤ calls in flight at crash time (counted by the mock's own
  billing ledger in the proof);
- 0 duplicate spend only when the provider honors idempotency keys (shown with the mock).

## Alternatives considered
- **Claim "exactly once"** — false against providers without idempotency keys; rejected on honesty.
- **At-most-once (mark done before calling)** — loses tasks on crashes, making paired results incomplete.
- **Cache keyed by prompt only** — collapses distinct samples and ignores params; wrong results.
- **No single-flight** — concurrent identical tasks (common at run start) pay N times.
- **A separate lease and heartbeat for cache reservations** — works, but duplicates ADR 0002's
  mechanism; pointing at the owning task's lease is enough.
- **Cache errors too** — a transient `5xx` would be replayed on every rerun and the task could never
  succeed.

## Consequences
- Re-running an unchanged experiment costs $0 and returns identical responses: "reproducible" in
  Verdict means *replay from cache*, since providers are not deterministic even at temperature 0.
- Cache invalidation is explicit: change anything in the key and it is a new entry; a model whose
  behavior changes behind the same name needs `model_revision` (documented limitation).
- Checking a stale reservation needs a join from the cache row to its owning task; cheap with the
  primary key.
- The cache grows without bound in the MVP; retention is a later decision.
