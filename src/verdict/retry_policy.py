"""What to do with a finished call: complete, retry later, or fail (SPEC §3.2, T4/T5/T6/T8)."""

import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Any


@dataclass(frozen=True)
class Succeeded:
    """The provider answered (T4). A wrong or refused answer is still a success: it is scored."""

    response: dict[str, Any]  # the provider's response body, stored in the cache


@dataclass(frozen=True)
class Retryable:
    """A failure worth trying again: 5xx, timeout (T5), or a 429 (T6, `consume_attempt=False`)."""

    reason: str
    consume_attempt: bool = True
    retry_after: timedelta | None = None  # the provider's hint (`Retry-After`), if any
    http_status: int | None = None  # None when no response came back (timeout, transport error)


@dataclass(frozen=True)
class Permanent:
    """A failure that retrying cannot fix, e.g. a 4xx other than 429 (T8)."""

    reason: str
    http_status: int | None = None


Outcome = Succeeded | Retryable | Permanent


@dataclass(frozen=True)
class Complete:
    pass


@dataclass(frozen=True)
class Retry:
    delay: timedelta
    consume_attempt: bool


@dataclass(frozen=True)
class Fail:
    reason: str


@dataclass(frozen=True)
class Cancel:
    """The run's budget cannot fit the task (T10). Never decided from a call's outcome."""

    reason: str


Decision = Complete | Retry | Fail | Cancel


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    base: timedelta = timedelta(seconds=1)
    cap: timedelta = timedelta(seconds=60)


def backoff(attempts: int, policy: RetryPolicy, rng: random.Random) -> timedelta:
    """Exponential backoff with full jitter: uniform in [0, min(cap, base * 2**attempts)]."""
    ceiling = min(policy.cap, policy.base * 2**attempts)
    return ceiling * rng.random()


def decide(outcome: Outcome, *, attempts: int, policy: RetryPolicy, rng: random.Random) -> Decision:
    """Turn the outcome of a call into the next queue transition.

    `attempts` is the number of attempts consumed before this call.
    """
    match outcome:
        case Succeeded():
            return Complete()
        case Permanent(reason=reason):
            return Fail(reason)
        case Retryable(consume_attempt=True) if attempts + 1 >= policy.max_attempts:
            return Fail(f"attempts exhausted: {outcome.reason}")
        case Retryable():
            delay = backoff(attempts, policy, rng)
            if outcome.retry_after is not None:
                delay = max(delay, outcome.retry_after)
            return Retry(delay, outcome.consume_attempt)
