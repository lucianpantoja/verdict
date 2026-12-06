"""Fault injection for the mock provider: latency, server errors, rate limits and hangs.

Faults are drawn from a seeded RNG, so a run against the mock is reproducible: the same seed and
the same request order give the same faults. A single request can also force a fault with the
`X-Mock-Fault` / `X-Mock-Latency-Ms` headers (see `FaultPlan.override`).
"""

import math
import os
import random
from dataclasses import dataclass, replace
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

FaultKind = Literal["none", "server_error", "rate_limit", "timeout"]

# Values accepted by the `X-Mock-Fault` header.
FaultHeader = Literal["none", "500", "503", "429", "timeout"]

ENV_VAR = "MOCK_FAULTS"


class FaultConfig(BaseModel):
    """How often, and how, the mock misbehaves. The default is a perfect provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    seed: int | None = None
    # Latency is log-normal, like real LLM latency: median in ms, sigma = spread (0 = constant).
    latency_median_ms: float = Field(default=0, ge=0)
    latency_sigma: float = Field(default=0, ge=0)
    # Fault probabilities per request; they are exclusive, so they must sum to at most 1.
    server_error_rate: float = Field(default=0, ge=0, le=1)
    rate_limit_rate: float = Field(default=0, ge=0, le=1)
    timeout_rate: float = Field(default=0, ge=0, le=1)
    # A "timeout" hangs this long, then answers normally (the call was still made, and billed).
    hang_seconds: float = Field(default=300, gt=0)
    retry_after_seconds: int = Field(default=1, ge=0)

    @model_validator(mode="after")
    def _rates_fit_in_one(self) -> Self:
        if self.server_error_rate + self.rate_limit_rate + self.timeout_rate > 1:
            raise ValueError("server_error_rate + rate_limit_rate + timeout_rate must be <= 1")
        return self


@dataclass(frozen=True)
class FaultPlan:
    """What happens to one request."""

    kind: FaultKind
    latency_seconds: float
    status_code: int = 200

    def override(self, fault: FaultHeader | None, latency_ms: float | None) -> "FaultPlan":
        """Apply the per-request headers on top of the drawn plan."""
        plan = self
        if fault is not None:
            plan = replace(plan, **_HEADER_FAULTS[fault])
        if latency_ms is not None:
            plan = replace(plan, latency_seconds=latency_ms / 1000)
        return plan


_HEADER_FAULTS: dict[str, dict[str, object]] = {
    "none": {"kind": "none", "status_code": 200},
    "500": {"kind": "server_error", "status_code": 500},
    "503": {"kind": "server_error", "status_code": 503},
    "429": {"kind": "rate_limit", "status_code": 429},
    "timeout": {"kind": "timeout", "status_code": 200},
}


class FaultInjector:
    """Draws one `FaultPlan` per request from a seeded RNG."""

    def __init__(self, config: FaultConfig) -> None:
        self.config = config
        self._rng = random.Random(config.seed)

    def draw(self) -> FaultPlan:
        c = self.config
        latency = 0.0
        if c.latency_median_ms > 0:
            ms = self._rng.lognormvariate(math.log(c.latency_median_ms), c.latency_sigma)
            latency = ms / 1000

        u = self._rng.random()
        if u < c.server_error_rate:
            status = self._rng.choice((500, 503))
            return FaultPlan("server_error", latency, status)
        u -= c.server_error_rate
        if u < c.rate_limit_rate:
            return FaultPlan("rate_limit", latency, 429)
        u -= c.rate_limit_rate
        if u < c.timeout_rate:
            return FaultPlan("timeout", latency)
        return FaultPlan("none", latency)


def config_from_env() -> FaultConfig:
    """Read the config from `MOCK_FAULTS` (JSON), e.g. `{"seed": 1, "server_error_rate": 0.1}`."""
    return FaultConfig.model_validate_json(os.environ.get(ENV_VAR) or "{}")
