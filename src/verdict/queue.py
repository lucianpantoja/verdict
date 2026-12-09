"""The task queue: claim, heartbeat and fenced completion (SPEC §3)."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

import psycopg
from psycopg.rows import class_row


@dataclass(frozen=True)
class ClaimedTask:
    """A task this worker now owns. `claim_count` is the fencing token for every later write."""

    id: int
    run_id: UUID
    item_index: int
    variant: str
    sample_index: int
    claim_count: int


async def claim(
    conn: psycopg.AsyncConnection,
    *,
    worker_id: str,
    limit: int,
    lease: timedelta,
    max_claims: int,
) -> list[ClaimedTask]:
    """Claim up to `limit` claimable tasks in claim order; return the ones this worker now owns."""
    cur = conn.cursor(row_factory=class_row(ClaimedTask))
    await cur.execute(
        """
        update tasks
        set status       = 'in_flight',
            locked_by    = %s,
            locked_until = now() + %s,
            claim_count  = claim_count + 1,
            updated_at   = now()
        where id in (
            select id
            from tasks
            where ((status = 'pending' and due_at <= now())
                   or (status = 'in_flight' and locked_until < now()))
              and claim_count < %s
            order by item_position, variant, sample_index
            limit %s
            for update skip locked
        )
        returning id, run_id, item_index, variant, sample_index, claim_count
        """,
        (worker_id, lease, max_claims, limit),
    )
    return await cur.fetchall()
