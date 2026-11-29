# 0002. PostgreSQL as the task queue (SKIP LOCKED + renewable lease + fencing)

- Status: Proposed
- Date: 2026-11-29

## Context
A run expands into thousands of tasks `(variant, item, sample)`. Each task is one slow, paid LLM
call followed by scoring. We need: no lost task when a worker dies, no two accepted results for the
same task, delayed retries, resumable runs, and SQL-queryable state for reports (per-variant
progress, missing pairs, spend). The run and its tasks must be created atomically.

The same pattern was built and measured in webhook-delivery (its ADRs 0002 and 0009). What differs
here is latency: a webhook has a 10 s timeout, an LLM completion can legitimately take minutes and
its latency is heavy-tailed. A fixed lease long enough for the worst case would make crash recovery
take just as long.

## Decision
We will use a `tasks` table in PostgreSQL as the queue.

- Workers claim due tasks with `SELECT … FOR UPDATE SKIP LOCKED LIMIT n` in a short transaction,
  set `status = 'in_flight'`, `locked_by`, `locked_until = now() + lease` and
  `claim_count = claim_count + 1`, and keep the returned `claim_count` as a **fencing token**.
- The provider call happens outside any transaction; no row lock or connection is held during I/O.
- **Heartbeat:** while a call is in flight, the worker renews its leases in batch every `lease / 3`,
  fenced by `claim_count`. A short lease (default 30 s) then gives fast recovery while long calls
  still finish. If a renewal affects 0 rows, the lease was lost: the worker cancels the call.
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

## Consequences
- One datastore with transactional run creation and queryable state.
- Heartbeats add one batched `UPDATE` per worker every `lease / 3` — negligible at this scale.
- The worker needs a heartbeat task and cancellation on lease loss: an asyncio design point
  (structured concurrency with `TaskGroup`, cancellation safety).
- Throughput ceiling is Postgres write capacity; far above what provider rate limits allow.
- Measured by proof P1 in `docs/DESIGN.md`.
