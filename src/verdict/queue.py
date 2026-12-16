"""The task queue: claim, heartbeat and fenced completion (SPEC §3)."""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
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
            (select body from requests r
             where r.run_id = tasks.run_id
               and r.item_index = tasks.item_index
               and r.variant = tasks.variant) as request
        """,
        (worker_id, lease, max_lease_expiries, limit),
    )
    return await cur.fetchall()


# Every write after the claim is fenced (SPEC §3.2): it only applies if this worker still owns the
# task with this token. Leaving `in_flight` also clears the lease (tasks_lease_iff_in_flight).
_FENCE = "where id = %s and status = 'in_flight' and claim_count = %s"


async def complete(conn: psycopg.AsyncConnection, task: ClaimedTask) -> bool:
    """Mark the task succeeded (T4). False if this worker no longer owns it."""
    cur = await conn.execute(
        "update tasks set status = 'succeeded', attempts = attempts + 1,"
        " locked_by = null, locked_until = null, updated_at = now() " + _FENCE,
        (task.id, task.claim_count),
    )
    return cur.rowcount == 1


async def retry(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    *,
    delay: timedelta,
    consume_attempt: bool,
) -> bool:
    """Put the task back to pending, claimable after `delay` (T5 and T6).

    `consume_attempt` is False for a 429, which is the provider's fault, not the task's.
    False if this worker no longer owns the task.
    """
    cur = await conn.execute(
        "update tasks set status = 'pending', attempts = attempts + %s, due_at = now() + %s,"
        " locked_by = null, locked_until = null, updated_at = now() " + _FENCE,
        (1 if consume_attempt else 0, delay, task.id, task.claim_count),
    )
    return cur.rowcount == 1


async def fail(conn: psycopg.AsyncConnection, task: ClaimedTask, *, reason: str) -> bool:
    """Mark the task failed for good (T8). False if this worker no longer owns it."""
    cur = await conn.execute(
        "update tasks set status = 'failed', failure_reason = %s, attempts = attempts + 1,"
        " locked_by = null, locked_until = null, updated_at = now() " + _FENCE,
        (reason, task.id, task.claim_count),
    )
    return cur.rowcount == 1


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
