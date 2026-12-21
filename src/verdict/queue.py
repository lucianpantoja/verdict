"""The task queue: claim, heartbeat and fenced completion (SPEC §3)."""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal, LiteralString
from uuid import UUID

import psycopg
from psycopg.rows import class_row


@dataclass(frozen=True)
class ClaimedTask:
    """A task this worker now owns. `claim_count` is the fencing token for every later write.

    `request` is the body rendered when the run was created (None for runs made without one).
    """

    id: int
    run_id: UUID
    item_index: int
    variant: str
    sample_index: int
    claim_count: int
    attempts: int
    worker_id: str
    request: dict[str, Any] | None = field(default=None, compare=False, repr=False)


async def claim(
    conn: psycopg.AsyncConnection,
    *,
    worker_id: str,
    limit: int,
    lease: timedelta,
    max_lease_expiries: int,
) -> list[ClaimedTask]:
    """Claim up to `limit` claimable tasks in claim order; return the ones this worker now owns."""
    cur = conn.cursor(row_factory=class_row(ClaimedTask))
    await cur.execute(
        """
        update tasks
        set status         = 'in_flight',
            expired_leases = expired_leases + (status = 'in_flight')::int,
            locked_by      = %s,
            locked_until   = now() + %s,
            claim_count    = claim_count + 1,
            updated_at     = now()
        where id in (
            select id
            from tasks
            where (status = 'pending' and due_at <= now())
               or (status = 'in_flight' and locked_until < now() and expired_leases + 1 < %s)
            order by item_position, variant, sample_index
            limit %s
            for update skip locked
        )
        returning id, run_id, item_index, variant, sample_index, claim_count, attempts,
            locked_by as worker_id,
            (select body from requests r
             where r.run_id = tasks.run_id
               and r.item_index = tasks.item_index
               and r.variant = tasks.variant) as request
        """,
        (worker_id, lease, max_lease_expiries, limit),
    )
    return await cur.fetchall()


@dataclass(frozen=True)
class Attempt:
    """One call to the provider, as recorded in `attempts` (SPEC §3.5, I4)."""

    outcome: Literal["succeeded", "retryable", "permanent", "cancelled"]
    latency: timedelta
    http_status: int | None = None
    error: str | None = None


# Every write after the claim is fenced (SPEC §3.2): it only applies if this worker still owns the
# task with this token. Leaving `in_flight` also clears the lease (tasks_lease_iff_in_flight).
_FENCE = "where id = %s and status = 'in_flight' and claim_count = %s"

_INSERT_ATTEMPT = """
    insert into attempts
        (task_id, claim_count, worker_id, outcome, http_status, error, latency_ms, accepted)
    values (%s, %s, %s, %s, %s, %s, %s, """


def _attempt_values(task: ClaimedTask, attempt: Attempt) -> tuple[object, ...]:
    latency_ms = round(attempt.latency.total_seconds() * 1000)
    return (
        task.id,
        task.claim_count,
        task.worker_id,
        attempt.outcome,
        attempt.http_status,
        attempt.error,
        latency_ms,
    )


async def _leave_in_flight(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    changes: LiteralString,
    values: tuple[object, ...],
    attempt: Attempt | None,
) -> bool:
    """Apply `changes` to the task if this worker still owns it, releasing the lease.

    With an `attempt`, the attempt is inserted by the same statement (a data-modifying CTE), so a
    crash can never keep one without the other; it is inserted even when fencing discards the
    transition, with `accepted = false` (I4). One statement, not a transaction: the worker shares
    its connection between concurrent tasks, so a transaction could take in their statements.
    """
    update = (
        "update tasks set " + changes + ", locked_by = null, locked_until = null,"
        " updated_at = now() " + _FENCE
    )
    fenced = (*values, task.id, task.claim_count)
    if attempt is None:
        cur = await conn.execute(update, fenced)
        return cur.rowcount == 1
    cur = await conn.execute(
        "with moved as ("
        + update
        + " returning id)"
        + _INSERT_ATTEMPT
        + "exists (select from moved)) returning accepted",
        (*fenced, *_attempt_values(task, attempt)),
    )
    row = await cur.fetchone()
    assert row is not None
    return row[0]


async def complete(
    conn: psycopg.AsyncConnection, task: ClaimedTask, attempt: Attempt | None = None
) -> bool:
    """Mark the task succeeded (T4). False if this worker no longer owns it."""
    return await _leave_in_flight(
        conn, task, "status = 'succeeded', attempts = attempts + 1", (), attempt
    )


async def retry(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    attempt: Attempt | None = None,
    *,
    delay: timedelta,
    consume_attempt: bool,
) -> bool:
    """Put the task back to pending, claimable after `delay` (T5, T6 and T7).

    `consume_attempt` is False for a 429, which is the provider's fault, not the task's.
    False if this worker no longer owns the task.
    """
    return await _leave_in_flight(
        conn,
        task,
        "status = 'pending', attempts = attempts + %s, due_at = now() + %s",
        (1 if consume_attempt else 0, delay),
        attempt,
    )


async def fail(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    attempt: Attempt | None = None,
    *,
    reason: str,
) -> bool:
    """Mark the task failed for good (T8). False if this worker no longer owns it."""
    return await _leave_in_flight(
        conn,
        task,
        "status = 'failed', failure_reason = %s, attempts = attempts + 1",
        (reason,),
        attempt,
    )


async def record_cancelled(
    conn: psycopg.AsyncConnection, task: ClaimedTask, *, latency: timedelta
) -> None:
    """Record a call cancelled because the lease was lost: the task is someone else's now, but the
    request may already have reached (and been billed by) the provider."""
    attempt = Attempt("cancelled", latency)
    await conn.execute(_INSERT_ATTEMPT + "false)", _attempt_values(task, attempt))


async def fail_crash_loops(conn: psycopg.AsyncConnection, *, max_lease_expiries: int) -> int:
    """Fail the tasks whose lease expired for the `max_lease_expiries`-th time (T9).

    The complement of the claim's filter on expired tasks: an expired task is either claimable or
    swept here, never stuck. Returns how many tasks were failed.
    """
    cur = await conn.execute(
        """
        update tasks
        set status         = 'failed',
            failure_reason = 'crash_loop',
            expired_leases = expired_leases + 1,
            locked_by      = null,
            locked_until   = null,
            updated_at     = now()
        where status = 'in_flight'
          and locked_until < now()
          and expired_leases + 1 >= %s
        """,
        (max_lease_expiries,),
    )
    return cur.rowcount


async def renew(conn: psycopg.AsyncConnection, task: ClaimedTask, *, lease: timedelta) -> bool:
    """Extend this worker's lease on the task (T3). False if the lease was lost."""
    cur = await conn.execute(
        "update tasks set locked_until = now() + %s, updated_at = now() " + _FENCE,
        (lease, task.id, task.claim_count),
    )
    return cur.rowcount == 1
