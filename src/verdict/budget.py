"""Budgets: reserve a call's worst-case cost before it starts, charge what it cost after (SPEC §6).

Money is `Decimal` here and `numeric` in Postgres: exact, never float.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import psycopg

from verdict.ledger import Charge, usage_of
from verdict.queue import ClaimedTask
from verdict.retry_policy import Outcome, Permanent, Retryable, Succeeded

MTOK = 1_000_000

# Upper bound on the tokens a chat message adds besides its content (role, separators). Byte-level
# BPE tokenizers never produce more tokens than bytes, so bytes + this overhead bounds the prompt.
MESSAGE_OVERHEAD_TOKENS = 8
REQUEST_OVERHEAD_TOKENS = 8


@dataclass(frozen=True)
class Price:
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal

    def cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        return (
            prompt_tokens * self.input_usd_per_mtok + completion_tokens * self.output_usd_per_mtok
        ) / MTOK


@dataclass(frozen=True)
class Reserved:
    """The worst case is held against the run's budget until the task leaves `in_flight`."""

    price: Price
    reserved_usd: Decimal


@dataclass(frozen=True)
class Deferred:
    """It fits once the calls in flight settle: try again later, without consuming an attempt."""


@dataclass(frozen=True)
class Exhausted:
    """It can never fit: spend only grows (T10)."""


@dataclass(frozen=True)
class NoPrice:
    model: str


@dataclass(frozen=True)
class Lost:
    """The task is no longer this worker's: nothing was reserved."""


Reservation = Reserved | Deferred | Exhausted | NoPrice | Lost


def prompt_token_bound(request: dict[str, Any]) -> int:
    """An upper bound on the prompt tokens of a request: its UTF-8 bytes plus overheads."""
    messages = request["messages"]
    content = sum(len(m["content"].encode()) for m in messages)
    return content + MESSAGE_OVERHEAD_TOKENS * len(messages) + REQUEST_OVERHEAD_TOKENS


async def reserve(
    conn: psycopg.AsyncConnection, task: ClaimedTask, request: dict[str, Any]
) -> Reservation:
    """Reserve the call's worst case: prompt bound × input price + `max_tokens` × output price."""
    model = request["model"]
    cur = await conn.execute(
        "select * from reserve_budget(%s, %s, %s, %s, %s)",
        (task.id, task.claim_count, model, prompt_token_bound(request), request["max_tokens"]),
    )
    row = await cur.fetchone()
    assert row is not None
    outcome, input_price, output_price, reserved_usd = row
    match outcome:
        case "reserved":
            return Reserved(Price(input_price, output_price), reserved_usd)
        case "deferred":
            return Deferred()
        case "exhausted":
            return Exhausted()
        case "no_price":
            return NoPrice(model)
        case _:
            return Lost()


def charge(outcome: Outcome | None, reservation: Reserved, *, model: str) -> Charge:
    """What a call cost, as far as Verdict can know (SPEC §6.3).

    A response with `usage` costs its tokens. An error response costs nothing (providers do not
    bill errors). Without a usable response — a timeout, a transport error, a cancelled call
    (`outcome` None), a 200 without `usage` — the provider may still have billed it: charge the
    worst case that was reserved.
    """
    match outcome:
        case Succeeded(response=response) if (usage := usage_of(response)) is not None:
            prompt_tokens, completion_tokens = usage
            cost = reservation.price.cost(prompt_tokens, completion_tokens)
            return Charge(model, prompt_tokens, completion_tokens, cost)
        case Retryable(http_status=status) | Permanent(http_status=status) if (
            status is not None and status != 200
        ):
            return Charge(model, None, None, Decimal(0))
        case _:
            return Charge(model, None, None, reservation.reserved_usd)


async def set_price(
    conn: psycopg.AsyncConnection,
    model: str,
    *,
    input_usd_per_mtok: Decimal,
    output_usd_per_mtok: Decimal,
) -> None:
    """Add a price for `model`, effective now. Older prices stay: the table is versioned."""
    await conn.execute(
        "insert into prices (model, input_usd_per_mtok, output_usd_per_mtok) values (%s, %s, %s)",
        (model, input_usd_per_mtok, output_usd_per_mtok),
    )
