import random
from datetime import timedelta

import pytest

from verdict.retry_policy import (
    Complete,
    Fail,
    Permanent,
    Retry,
    Retryable,
    RetryPolicy,
    Succeeded,
    backoff,
    decide,
)

POLICY = RetryPolicy(max_attempts=4, base=timedelta(seconds=1), cap=timedelta(seconds=60))


def decide_with(outcome, attempts=0):
    return decide(outcome, attempts=attempts, policy=POLICY, rng=random.Random(0))


def test_success_completes() -> None:
    assert decide_with(Succeeded({})) == Complete()


def test_permanent_fails_with_its_reason() -> None:
    assert decide_with(Permanent("http 400")) == Fail("http 400")


def test_retryable_retries_and_consumes_an_attempt() -> None:
    decision = decide_with(Retryable("http 503"), attempts=1)
    assert isinstance(decision, Retry) and decision.consume_attempt
    assert timedelta(0) <= decision.delay <= timedelta(seconds=2)


def test_the_last_attempt_fails_instead_of_retrying() -> None:
    assert decide_with(Retryable("http 503"), attempts=3) == Fail("attempts exhausted: http 503")


def test_a_rate_limit_never_exhausts_attempts_and_honors_retry_after() -> None:
    hint = timedelta(seconds=7)
    decision = decide_with(
        Retryable("http 429", consume_attempt=False, retry_after=hint), attempts=3
    )
    assert isinstance(decision, Retry)
    assert not decision.consume_attempt
    assert decision.delay >= hint


@pytest.mark.parametrize("attempts", range(10))
def test_backoff_stays_under_the_exponential_ceiling_and_the_cap(attempts: int) -> None:
    rng = random.Random(attempts)
    ceiling = min(timedelta(seconds=60), timedelta(seconds=2**attempts))
    delays = [backoff(attempts, POLICY, rng) for _ in range(200)]
    assert all(timedelta(0) <= d <= ceiling for d in delays)
    assert max(delays) > ceiling * 0.9  # full jitter: spread over the whole range
