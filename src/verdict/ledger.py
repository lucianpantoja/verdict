"""The ledger: the only record of money (SPEC §6.4).

Rows are written by the queue, in the same statement as the task's transition: a `call` row with
every attempt that had a reservation, a `cache_hit` row ($0) when a stored response completes a
task. The table is append-only (a trigger refuses UPDATE and DELETE).
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg


@dataclass(frozen=True)
class Charge:
    """What one call cost, or what one cache hit saved (then `cost_usd` is 0)."""

    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    cost_usd: Decimal


def usage_of(response: dict[str, Any]) -> tuple[int, int] | None:
    """`(prompt_tokens, completion_tokens)` from an OpenAI-style response, or None if absent."""
    usage = response.get("usage")
    try:
        return int(usage["prompt_tokens"]), int(usage["completion_tokens"])  # type: ignore[index]
    except (TypeError, KeyError, ValueError):
        return None


@dataclass(frozen=True)
class VariantSpend:
    variant: str
    calls: int
    cache_hits: int
    prompt_tokens: int  # billed tokens only: calls with usage
    completion_tokens: int
    cost_usd: Decimal


async def spend_by_variant(conn: psycopg.AsyncConnection, run_id: UUID) -> list[VariantSpend]:
    """The run's spend per variant, from the ledger alone."""
    cur = await conn.execute(
        """
        select t.variant,
               count(*) filter (where l.kind = 'call'),
               count(*) filter (where l.kind = 'cache_hit'),
               coalesce(sum(l.prompt_tokens) filter (where l.kind = 'call'), 0),
               coalesce(sum(l.completion_tokens) filter (where l.kind = 'call'), 0),
               sum(l.cost_usd)
        from ledger l
        join tasks t on t.id = l.task_id
        where l.run_id = %s
        group by t.variant
        order by t.variant
        """,
        (run_id,),
    )
    return [VariantSpend(*row) for row in await cur.fetchall()]
