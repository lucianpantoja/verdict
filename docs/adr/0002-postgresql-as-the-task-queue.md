# 0002. PostgreSQL as the task queue (SKIP LOCKED + renewable lease + fencing)

- Status: Accepted
- Date: 2026-12-02

## Context
A run expands into thousands of tasks `(variant, item, sample)`. Each task is one slow, paid LLM
call followed by scoring. We need: no lost task when a worker dies, no two accepted results for the
same task, delayed retries, resumable runs, and SQL-queryable state for reports (per-variant
progress, missing pairs, spend). The run and its tasks must be created atomically.

The same pattern was built and measured in webhook-delivery (its ADRs 0002 and 0009). What differs
here is latency: a webhook has a 10 s timeout, an LLM completion can legitimately take minutes and
its latency is heavy-tailed. A fixed lease long enough for the worst case would make crash recovery
take just as long.

Two further forces are specific to Verdict. A task can crash its worker (out of memory, a parser
bug), which no attempt counter observes. And results are analyzed in pairs (DESIGN §7.1): a run that
stops early is only useful if the tasks it completed form complete, unbiased pairs.

## Decision
We will use a `tasks` table in PostgreSQL as the queue.

- Workers claim due tasks with `SELECT … FOR UPDATE SKIP LOCKED LIMIT n` in a short transaction,
  set `status = 'in_flight'`, `locked_by`, `locked_until = now() + lease` and
  `claim_count = claim_count + 1`, and keep the returned `claim_count` as a **fencing token**.
  All lease timestamps use the database clock (`now()`), never the worker's.
- The provider call happens outside any transaction; no row lock or connection is held during I/O.
- **Heartbeat:** while a call is in flight, the worker renews its leases in batch every `lease / 3`,
  fenced by `claim_count`. A short lease (default 30 s) then gives fast recovery while long calls
  still finish. If a renewal affects 0 rows, the lease was lost: the worker cancels the call.
- **Local lease deadline.** A renewal that fails with an error (timeout, dropped connection) does not
  tell the worker whether it still owns the task. The worker therefore keeps a local deadline on a
  monotonic clock, set to the lease expiry minus a safety margin (default 2 s) and pushed forward
  only by a confirmed renewal. When the deadline passes, the worker cancels the call on its own:
  *if ownership is uncertain, behave as if it was lost*. Correctness is already guaranteed by
  fencing; this bounds duplicate spend.
- **Crash-loop cap.** Expired leases are counted per task (`expired_leases`), separately from the
  attempt budget, which only counts failures the worker observed, and from `claim_count`, which also
  grows on ordinary retries. A task whose lease expires `max_lease_expiries` times (default 5)
  becomes `failed` with reason `crash_loop` and is never claimed again. *(Amended 2026-12-09: the
  first version capped `claim_count`, which a `429` storm alone would exhaust.)*
- **Pair-preserving order.** At run creation every item gets a random position, drawn from a seed
  stored on the run. The claim orders by `(item_position, variant, sample)`, so all variants of an
  item run together. A run interrupted early (budget, cancellation) leaves mostly complete pairs over a
  random subset of items, instead of one variant finished and a biased prefix of the dataset.
- Completion, retry scheduling and failure are fenced:
  `WHERE id = $1 AND status = 'in_flight' AND claim_count = $token`.
- Claimable = `pending` and due, or `in_flight` with an expired lease, served by a partial index on
  the due timestamp (same technique as webhook-delivery ADR 0009).
- Run creation inserts the run and all its tasks in one transaction (`COPY` or multi-row insert).

## Alternatives considered
- **Redis/RabbitMQ/SQS as the queue** — a second source of truth and a dual write with the run row;
  delayed retries and "which pairs are missing for variant B" become awkward.
- **Fixed long lease (e.g. 10 min)** — simple, but a `kill -9` stalls those tasks for 10 minutes.
- **Durable workflow engines (Temporal, etc.)** — solve this, but hide exactly the mechanism this
  project exists to demonstrate.
- **Ignore heartbeat errors until the database answers** — leaves a window where two workers pay for
  the same call.
- **Claim in creation order (FIFO)** — an interrupted run wastes spend on unpaired tasks and keeps
  only the first items of the dataset, which may be ordered by difficulty or source.

## Consequences
- One datastore with transactional run creation and queryable state.
- Heartbeats add one batched `UPDATE` per worker every `lease / 3` — negligible at this scale.
- The worker needs a heartbeat task, a local deadline and cancellation on lease loss: an asyncio
  design point (structured concurrency with `TaskGroup`, cancellation safety).
- A crashing input fails after `max_lease_expiries` crashes instead of taking down workers forever.
- The item position must be indexed together with the due timestamp for the claim to stay cheap.
- Throughput ceiling is Postgres write capacity; far above what provider rate limits allow.
- Measured by proof P1 in `docs/DESIGN.md`.
