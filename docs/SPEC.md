# Verdict — Specification

> Status: **Skeleton** · Last updated: 2026-12-02
>
> The source of truth for *behavior*: states, transitions, invariants and contracts. `docs/DESIGN.md`
> says why the system exists and what it must prove; `docs/adr/` says why each decision was made.
> This file must stay in sync with the code: a behavior change updates this file in the same PR.
> Sections marked **TBD (Mn)** are filled in by the milestone that implements them.

## 1. Glossary

| Term | Definition |
|---|---|
| **Dataset** | Immutable list of items (`input`, `expected`, metadata), identified by the hash of its content. |
| **Item** | One row of a dataset. The unit of statistical analysis. |
| **Variant** | One configuration under test: provider, model, params and prompt template. |
| **Baseline** | The variant every other variant is compared against. |
| **Experiment** | Dataset + ≥ 2 variants + scorer + analysis plan + budget, declared in a YAML file. |
| **Run** | One execution of an experiment. Owns its tasks, its spend and its report. |
| **Task** | `(run, variant, item, sample_index)`: one model response and one score. One row in `tasks`. |
| **Sample index** | Index of a repeated sample of the same item and variant under stochastic decoding. |
| **Attempt** | One try of a task against a provider, with its outcome. Every attempt is recorded. |
| **Claim** | Taking ownership of a task: sets the lease and increments `claim_count`. |
| **Lease** | Time-limited ownership of a task (`locked_until`, database clock). |
| **Heartbeat** | Periodic, fenced renewal of a worker's leases while its calls are in flight. |
| **Fencing token** | The `claim_count` returned by a claim. Every later write by that worker must match it. |
| **Local deadline** | The worker's monotonic-clock estimate of its own lease expiry, minus a safety margin. |
| **Item index** | 0-based line of an item in its dataset: identifies the item a task evaluates. |
| **Item position** | Random position of an item in the claim order, drawn from the run's seed. |
| **Cache key** | `sha256` of the canonical JSON of everything that determines a request (§4.1). |
| **Single-flight** | At most one in-progress provider call per cache key. |
| **Model failure** | Refusal, unparsable output, wrong answer: a *score*, part of the results. |
| **Infra failure** | Timeout, `5xx` after retries, budget cancellation: *missing data* in the analysis. |
| **Ledger** | Append-only record of every billable call: tokens, cost, latency, cache hit or miss. |
| **Reservation** | Worst-case cost held against the run budget before a call, reconciled after it. |

## 2. Configuration defaults

| Name | Default | Source |
|---|---|---|
| `lease` | 30 s | ADR 0002 |
| `heartbeat_interval` | `lease / 3` | ADR 0002 |
| `local_deadline_margin` | 2 s | ADR 0002 |
| `max_lease_expiries` | 5 | ADR 0002 |
| `max_attempts` | 4 (a `429` never consumes one) | `retry_policy.RetryPolicy` |
| Backoff | Exponential with full jitter: uniform in `[0, min(60 s, 1 s · 2^attempts)]`, at least `Retry-After` | DESIGN F6 |
| `alpha` | 0.05 | ADR 0006 |
| Missing-rate threshold | 5% | ADR 0006 |
| Bootstrap resamples | 10,000, seeded | ADR 0006 |

## 3. Task lifecycle

### 3.1 States

| State | Meaning | Terminal |
|---|---|---|
| `pending` | Waiting to be claimed; claimable once `due_at ≤ now()`. | no |
| `in_flight` | Claimed by a worker holding a lease. | no |
| `succeeded` | Response recorded and scored (a model failure is still `succeeded`). | yes |
| `failed` | Gave up: permanent error, attempts exhausted, or `crash_loop`. | yes |
| `cancelled` | Not executed because the budget ran out or the run was cancelled. | yes |

### 3.2 Transitions

All writes after the claim are **fenced**:
`WHERE id = $id AND status = 'in_flight' AND claim_count = $token`. A fenced write that affects 0
rows means the worker lost the task; it discards its result and does not retry the write.

| # | From | To | Trigger | Effect |
|---|---|---|---|---|
| T1 | `pending` (due) | `in_flight` | Claim | `claim_count += 1`, `locked_by`, `locked_until = now() + lease` |
| T2 | `in_flight` (lease expired) | `in_flight` | Claim by another worker | Same as T1, plus `expired_leases += 1`; the old owner's token is now stale |
| T3 | `in_flight` | `in_flight` | Heartbeat | `locked_until = now() + lease` (fenced, batched) |
| T4 | `in_flight` | `succeeded` | Response cached and scored | Score stored; lease cleared |
| T5 | `in_flight` | `pending` | Retryable error (`5xx`, timeout) with attempts left | `due_at = now() + backoff`; attempt consumed |
| T6 | `in_flight` | `pending` | `429` / `Retry-After` | `due_at` after the pause; attempt **not** consumed |
| T7 | `in_flight` | `pending` | Cache key `in_progress` with a live owner | Deferred; attempt **not** consumed |
| T8 | `in_flight` | `failed` | Permanent error (`4xx`) or attempts exhausted | Reason recorded |
| T9 | `in_flight` (lease expired) | `failed` | Crash-loop sweep, when this expiry is the `max_lease_expiries`-th | `expired_leases += 1`, reason `crash_loop`; never claimed again |
| T10 | `pending`, or `in_flight` before calling | `cancelled` | Budget exhausted (§6.2) or run cancelled | Reason `budget exhausted`; the run's other `pending` tasks too |

- T10 and `in_flight` tasks (decided 2026-12-21): tasks already calling finish. Their calls are
  reserved, so they cannot overshoot the budget, and their responses are paid for anyway.

### 3.3 Claim order and claimability
- Claimable: `status = 'pending' AND due_at ≤ now()`, or `status = 'in_flight' AND locked_until < now()`
  when this expiry is not yet the `max_lease_expiries`-th (`expired_leases + 1 < max_lease_expiries`).
  The expired tasks that are excluded are failed by the crash-loop sweep (T9), so an expired task is
  either claimable or sweepable, never stuck.
- `claim_count` is not capped: it grows on every claim, ordinary retries included.
- Order: `(item_position, variant, sample_index)`, so an interrupted run leaves complete pairs over a
  random subset of items (ADR 0002).
- Served by the partial index `tasks_claimable_idx` on `(item_position, variant, sample_index)`
  `WHERE status IN ('pending', 'in_flight')`. The time conditions stay in the query: an index
  predicate must be immutable, so it cannot use `now()`.
- Enforced by the schema: `in_flight` if and only if `locked_by` and `locked_until` are set; a
  `failed` task has a `failure_reason`; one task per `(run_id, item_index, variant, sample_index)`.

### 3.4 Worker-side rules
- The provider call happens outside any transaction.
- A heartbeat that affects 0 rows → the lease is lost → cancel the call.
- A heartbeat that errors does not prove ownership: the **local deadline** is not extended, and when it
  passes the worker cancels the call on its own.

### 3.5 Invariants
- **I1** A task has at most one accepted result (fencing).
- **I2** No task stays non-terminal forever while workers are alive (lease expiry + `max_lease_expiries`).
- **I3** `claim_count` never decreases.
- **I4** Every attempt is recorded, including those whose result was discarded by fencing.

### 3.6 Attempts
One row in `attempts` per call to the provider: `task_id`, `claim_count` (the lease that made the
call), `worker_id`, `outcome`, `http_status`, `error`, `latency_ms`, `accepted`. Money is not here:
a call's cost is its ledger row (§6.4). Cache hits and deferrals (T7, budget) call nothing and
record no attempt.

| `outcome` | When | `http_status` | `error` |
|---|---|---|---|
| `succeeded` | The provider answered (T4) | 200 | null |
| `retryable` | `5xx`, `429`, timeout, transport error, broken `200` body (T5, T6) | if a response came back | the reason |
| `permanent` | Other `4xx` (T8) | the status | the reason |
| `cancelled` | The lease was lost and the call cancelled (§3.4); the request may have been billed | null | null |

- An attempt is written **in the same statement** as the task's fenced transition (a data-modifying
  CTE: `with moved as (update tasks … returning id) insert into attempts … exists (select from moved)`).
  A crash keeps both or neither. The attempt is inserted even when fencing discards the transition,
  with `accepted = false` (I4). One statement and not a transaction: a worker shares its connection
  between concurrent tasks, and a transaction would take in their statements too.
- A cancelled call has no transition: its attempt is inserted alone, with `accepted = false`.
- A worker killed between the call and the write records nothing for that call; the lease expires
  and the next claim makes a new attempt. The provider's bill (`Idempotency-Key`) is the only trace.
- Enforced by the schema: at most one accepted attempt per `(task_id, claim_count)` (partial unique
  index); a `cancelled` attempt is never accepted; `error` is set exactly for `retryable` and
  `permanent`.

## 4. Response cache

### 4.1 Cache key
`sha256(canonical_json({provider, model, model_revision, params, rendered_messages, sample_index}))`,
computed from the request **after** Pydantic validation (ADR 0003). Canonical JSON: sorted keys, no
insignificant whitespace, UTF-8, non-finite numbers rejected.

The key is computed both from the body in memory (run creation) and from the body read back from
`jsonb` (workers), so the two must be identical for every valid input. Two values are not preserved by
`jsonb` and are therefore handled at validation (§5.1): `-0.0` (normalized to `0.0`) and the NUL
character (rejected). Implementation: `verdict.cache_key`; the round trip is a property test.

### 4.2 Row states

| State | Meaning |
|---|---|
| *(absent)* | Nobody has requested this key. |
| `in_progress` | Reserved by the owner `(task_id, claim_count)`; the call is (or was) in flight. |
| `completed` | Response stored; reusable at $0 by any task, in any run. |

### 4.3 Transitions

| # | From | To | Trigger |
|---|---|---|---|
| C1 | absent | `in_progress` | `INSERT … ON CONFLICT DO NOTHING` wins the reservation |
| C2 | `in_progress` | `completed` | Owner stores the response (write-ahead, before scoring) |
| C3 | `in_progress` (stale) | `in_progress` (new owner) | Owner task is no longer `in_flight` with that `claim_count` and a live lease; conditional takeover |

A task that finds:
- `completed` → reuses the response, ledger entry as cache hit ($0);
- `in_progress` with a live owner → T7 (deferred);
- `in_progress` with a stale owner → C3, then calls the provider.

After an infra failure the owner leaves its `in_progress` row in place (decided 2026-12-16): the retry
puts its task back to `pending`, so the owner is no longer live and the next task to reach the key
takes it over (C3), possibly the same task under a new `claim_count`. A crash and an infra failure
follow the same path; there is no cleanup write.

The owner is **live** iff its task exists, is `in_flight`, has the reservation's `claim_count` and an
unexpired lease. C1 and C3 are one statement (`insert … on conflict do update … where` the owner is
not live), so two tasks can never both take over a dead owner (`cache.reserve`). `owner_task_id` has
no foreign key: the cache outlives runs, and a deleted owner is simply a dead one.

**Write-ahead (C2, `cache.store`).** A paid response is stored before the task completes. The first
response to arrive wins, whoever owns the reservation (decided 2026-12-18): a paid response is valid
data for its key and a `completed` row never changes. A later response is not stored; its task uses
the stored one. `owner_*` of a completed row names the task that produced it.

**In the worker (`worker.run_task`).** Before calling: `Hit` → T4 at $0 without a call; `Busy` → T7
(back to `pending` after `busy_delay` with jitter, no attempt consumed); `Reserved` → call. The cache
key is also sent as `Idempotency-Key`.

### 4.4 What is cached
- Every **model response**, including refusals, wrong answers and unparsable output.
- Never an **infra failure** (`429`, `5xx`, timeout, dropped connection).

## 5. Run lifecycle

### 5.1 Creation (`experiment.load_experiment`, `experiment.start_run`)
1. The experiment (YAML) is validated: unknown keys are errors, ≥ 2 variants, names match
   `^[a-z0-9][a-z0-9_-]*$`, `max_tokens` is required (it bounds a call's worst-case cost, §6).
2. The dataset (JSONL) is validated line by line: `input` (required), `expected`, `metadata`; no
   other keys, no blank lines. The item index is the 0-based line number. The dataset is identified by
   the `sha256` of the file's bytes.
3. Each variant's prompt (Jinja2, `StrictUndefined`) is rendered for every item, with `input` and
   `metadata` only: the template never sees `expected`. An undefined name or an empty prompt fails
   the whole load.
   Strings containing NUL (`\u0000`) are rejected: Postgres `text` and `jsonb` cannot store them.
   A `temperature` of `-0.0` is normalized to `0.0` (`jsonb` has no negative zero).
4. In one transaction: the run (with the validated experiment and the dataset hash), all its tasks
   (item positions shuffled with the run's seed) and one request body per (item, variant).
   Samples share their request body; the cache key adds the sample index (§4.1).

Rendering once, at creation, makes a run self-contained: editing the files afterwards does not change
a run in progress. A claim returns each task with its request body.

TBD (M2): run states, cancellation and completion.

## 6. Budgets and ledger
Money is `numeric` in Postgres and `Decimal` in Python: exact, never float. Prices are per million
tokens, as providers publish them.

### 6.1 Prices
`prices(model, effective_from, input_usd_per_mtok, output_usd_per_mtok)`, versioned: a call uses the
newest row with `effective_from ≤ now()`, and old rows stay. Every model of an experiment must have a
price when the run starts (`start_run`), even without a money limit: calls are always costed (local
models at $0).

### 6.2 Reservations
An experiment's optional `budget: {max_usd, max_calls}` is stored on the run (`budget_usd`,
`max_calls`; null means no limit). The run also keeps `spent_usd` and `calls`.

Before calling (after the cache, so a hit costs nothing), the worker reserves the call's worst case:

```
worst_case = prompt_bound × input_price + max_tokens × output_price     (per million tokens)
prompt_bound = UTF-8 bytes of the messages + 8 per message + 8
```

The prompt bound is an upper bound, not an estimate: byte-level BPE never produces more tokens than
bytes. `max_tokens` is required by the experiment schema (§5.1) for this reason.

`reserve_budget(task, claim_count, model, prompt_bound, max_tokens)`, one Postgres function:

| Result | Condition | Worker |
|---|---|---|
| `exhausted` | `spent + worst_case > budget_usd`, or `calls + 1 > max_calls` | T10 (`queue.cancel_for_budget`) |
| `deferred` | `spent + held + worst_case > budget_usd`, or `calls + held_calls + 1 > max_calls` | back to `pending` after `busy_delay` with jitter, no attempt consumed |
| `reserved` | otherwise: `tasks.reserved_usd = worst_case` | calls |
| `no_price` | no price in force for the model | T8 |
| `lost` | the task is no longer this claim's | nothing (like a lost lease) |

`held` is the sum of `reserved_usd` over the run's tasks with an unexpired lease. Spend only grows, so
`exhausted` is final; `deferred` resolves when calls in flight settle.

- **Why a function:** one statement reads with the snapshot taken when it started; after waiting for
  the run's lock it would sum the reservations from before the wait, and two workers could both take
  the last dollar. The function locks the run row first (`for update`), and each later query takes a
  new snapshot (READ COMMITTED), so it sees every reservation committed before it got the lock. It is
  still called as one statement: atomic, no open transaction on the worker's shared connection.
- **Release:** a reservation lives on the task row while it is `in_flight` (CHECK
  `tasks_reservation_in_flight`). Every transition out of `in_flight` clears it, a new claim of an
  expired lease clears it, and an expired lease stops counting at once ("released by lease expiry").

### 6.3 Charging
A call is charged to its run in the same statement as its attempt (§3.6) and transition, whether or
not fencing accepts the result: the money was spent. A `call` row goes into the ledger (§6.4), and
`runs.spent_usd += cost`, `runs.calls += 1`.

| The call | Cost |
|---|---|
| Got a response with `usage` | `prompt_tokens × input + completion_tokens × output` (the price that was reserved) |
| Got an error response (`4xx`, `429`, `5xx`) | $0: providers do not bill errors |
| Got no usable response (timeout, transport error, a `200` without `usage`, cancelled) | the worst case reserved: the provider may have billed it |

Invariants (chaos test): `runs.spent_usd = Σ ledger.cost_usd`, `runs.calls` = the run's `call` rows,
and every attempt has exactly one `call` row. In P5 the spend equals the mock's own billing and
stays ≤ the budget.

**Bound on overshoot:** a worker killed between its call and its write charges nothing, and its
reservation is released when the lease expires; the provider may have billed that call. So spend can
exceed the budget by at most the worst cases of calls in flight on workers that died (N4); the
mock's billing ledger measures it.

### 6.4 Ledger
The only record of money. `attempts` says what happened; the ledger says what it cost; `runs.spent_usd`
and `runs.calls` are derived from it and kept on the run only so `reserve_budget` reads one row.

| Column | |
|---|---|
| `run_id`, `task_id` | the task the row belongs to |
| `attempt_id` | the call's attempt; null for a cache hit (CHECK: set iff `kind = 'call'`) |
| `kind` | `call` or `cache_hit` |
| `model` | the request's model |
| `prompt_tokens`, `completion_tokens` | from the response's `usage`; null when there was none |
| `cost_usd` | §6.3; always 0 for a cache hit (CHECK) |

- **`call`:** one per attempt that had a reservation, in the same statement as the attempt and the
  charge to the run, whether or not fencing accepts the result. Latency and outcome are on the
  attempt (`attempt_id`).
- **`cache_hit`:** one when a stored response completes the task, in the same statement as the
  completion and only if it applies. A fenced-out hit saved nothing; the claim that completes the
  task records its own. The tokens are the stored response's: what the hit would have cost.
- **Append-only:** a row-level trigger refuses `UPDATE` and `DELETE` (cascades included); a
  correction is a new row. Runs and tasks with ledger rows cannot be deleted (foreign keys without
  cascade). `TRUNCATE` stays possible as an administrative reset.
- Calls of tasks without a request body (test runs made with `create_run` alone) have no model and
  no reservation: they get an attempt but no ledger row.
- `ledger.spend_by_variant(run_id)`: calls, cache hits, billed tokens and cost per variant, from
  the ledger alone (for the report, §10).

## 7. Rate limiting
TBD (M3): Redis keys, the token-bucket Lua script contract, the `Retry-After` pause key, fallback when
Redis is unavailable.

## 8. HTTP API
TBD (M1): endpoints, request/response schemas, errors.

## 9. Mock provider
TBD (M0–M1): `POST /v1/chat/completions` contract (OpenAI-compatible subset), fault-injection
configuration.

**Billing ledger** (`GET /v1/billing`): every successful completion is billed (key, model, tokens);
errors are not. It is the oracle for the cost proofs, independent of Verdict's own ledger.
**`Idempotency-Key`** (off by default, `honor_idempotency`): a key that already has a stored success
is answered from it and not billed; only successes are stored, so a retry after a `5xx` is processed
again. Concurrent requests with the same key are both processed (no `409`).

## 10. Report
TBD (M4): JSON schema, Markdown layout, missing-data and sensitivity sections, the gate verdict.
