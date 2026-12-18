"""The response cache with single-flight (SPEC §4, ADR 0003)."""

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from verdict.queue import ClaimedTask


@dataclass(frozen=True)
class Hit:
    """The response is already stored: reuse it at $0."""

    response: dict[str, Any]


@dataclass(frozen=True)
class Reserved:
    """This task owns the key now (C1 or C3): it calls the provider."""


@dataclass(frozen=True)
class Busy:
    """A live task owns the key: defer without consuming an attempt (T7)."""


Reservation = Hit | Reserved | Busy


async def reserve(conn: psycopg.AsyncConnection, key: str, task: ClaimedTask) -> Reservation:
    """Reserve `key` for `task`, or say why not (SPEC §4.3)."""
    # C1 and C3 in one statement. A new key is inserted (C1). An existing in_progress key whose
    # owner is dead is taken over (C3). The owner is live only if its task is still in flight with
    # the same claim_count and an unexpired lease; anything else (retried, finished, crashed,
    # deleted) is dead. A completed key or a live owner leave the row untouched: no row returned.
    cur = await conn.execute(
        """
        insert into cache (key, status, owner_task_id, owner_claim_count)
        values (%(key)s, 'in_progress', %(task_id)s, %(claim_count)s)
        on conflict (key) do update
        set owner_task_id     = excluded.owner_task_id,
            owner_claim_count = excluded.owner_claim_count,
            updated_at        = now()
        where cache.status = 'in_progress'
          and not exists (
              select 1
              from tasks t
              where t.id = cache.owner_task_id
                and t.status = 'in_flight'
                and t.claim_count = cache.owner_claim_count
                and t.locked_until > now()
          )
        returning key
        """,
        {"key": key, "task_id": task.id, "claim_count": task.claim_count},
    )
    if await cur.fetchone() is not None:
        return Reserved()

    cur = await conn.execute("select status, response from cache where key = %s", (key,))
    row = await cur.fetchone()
    assert row is not None  # rows are never deleted
    status, response = row
    return Hit(response) if status == "completed" else Busy()


async def store(
    conn: psycopg.AsyncConnection, key: str, response: dict[str, Any], task: ClaimedTask
) -> dict[str, Any]:
    """Write-ahead of a paid response (C2): store it before the task completes. Return the response
    the cache holds for `key`, which every task must use.

    The first response to arrive wins, whoever owns the reservation: a paid response is valid data
    for its key, and a completed row never changes. A later response (e.g. from a worker whose lease
    expired mid-call) is not stored; its task uses the stored one instead (SPEC 4.3).
    """
    cur = await conn.execute(
        """
        update cache
        set status            = 'completed',
            response          = %s,
            owner_task_id     = %s,
            owner_claim_count = %s,
            updated_at        = now()
        where key = %s and status = 'in_progress'
        returning response
        """,
        (Jsonb(response), task.id, task.claim_count, key),
    )
    row = await cur.fetchone()
    if row is None:  # someone stored first
        cur = await conn.execute(
            "select response from cache where key = %s and status = 'completed'", (key,)
        )
        row = await cur.fetchone()
        assert row is not None  # rows are never deleted, and only in_progress rows are updated
    return row[0]
