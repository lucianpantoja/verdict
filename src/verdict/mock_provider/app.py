"""FastAPI app of the mock provider.

Run it with: `uv run uvicorn verdict.mock_provider.app:app --port 8001`
Faults are configured with the `MOCK_FAULTS` environment variable (JSON, see `faults.FaultConfig`).
Every successful completion is billed (`GET /v1/billing`); with `honor_idempotency`, a repeated
`Idempotency-Key` is answered from the stored response without billing (see `billing.py`).
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from verdict.mock_provider.billing import Billing
from verdict.mock_provider.faults import (
    FaultConfig,
    FaultHeader,
    FaultInjector,
    FaultPlan,
    config_from_env,
)
from verdict.mock_provider.schemas import (
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    ErrorDetail,
    ErrorResponse,
    Usage,
)

MODEL_PREFIX = "mock-"


class ProviderError(Exception):
    """An error answered in the OpenAI error envelope: `{"error": {...}}`."""

    def __init__(
        self, status_code: int, detail: ErrorDetail, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(detail.message)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


def count_tokens(text: str) -> int:
    """Mock tokenizer: one token per whitespace-separated word."""
    return len(text.split())


def request_fingerprint(request: ChatCompletionRequest) -> str:
    """SHA-256 of the canonical JSON of the validated request."""
    canonical = json.dumps(
        request.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def complete(request: ChatCompletionRequest, created: int) -> ChatCompletionResponse:
    """Deterministic completion: echoes the last user message, truncated to `max_tokens`."""
    last_user = next(m for m in reversed(request.messages) if m.role == "user")
    words = last_user.content.split()
    finish_reason = "stop"
    if request.max_tokens is not None and len(words) > request.max_tokens:
        words = words[: request.max_tokens]
        finish_reason = "length"

    prompt_tokens = sum(count_tokens(m.content) for m in request.messages)
    completion_tokens = len(words)
    return ChatCompletionResponse(
        id=f"chatcmpl-{request_fingerprint(request)[:24]}",
        created=created,
        model=request.model,
        choices=[
            Choice(
                index=0,
                message=AssistantMessage(content="echo: " + " ".join(words)),
                finish_reason=finish_reason,
            )
        ],
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def fault_error(plan: FaultPlan, retry_after_seconds: int) -> ProviderError | None:
    """The error an injected fault answers with, or None if the request should succeed."""
    if plan.kind == "server_error":
        detail = ErrorDetail(message="The server had an error.", type="server_error")
        return ProviderError(plan.status_code, detail)
    if plan.kind == "rate_limit":
        detail = ErrorDetail(
            message="Rate limit reached.", type="rate_limit_error", code="rate_limit_exceeded"
        )
        return ProviderError(429, detail, headers={"Retry-After": str(retry_after_seconds)})
    return None


def create_app(
    clock: Callable[[], float] = time.time,
    faults: FaultConfig | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    honor_idempotency: bool = False,
) -> FastAPI:
    """Build the app.

    `clock` and `sleep` are injectable so tests control `created` and never actually wait.
    `faults` defaults to a perfect provider. The billing ledger is `app.state.billing`.
    """
    app = FastAPI(title="Verdict mock provider")
    injector = FaultInjector(faults or FaultConfig())
    billing = Billing(honor_idempotency=honor_idempotency)
    app.state.billing = billing

    @app.exception_handler(ProviderError)
    async def provider_error(_: Request, exc: ProviderError) -> JSONResponse:
        body = ErrorResponse(error=exc.detail)
        return JSONResponse(
            status_code=exc.status_code, content=body.model_dump(), headers=exc.headers
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/billing")
    async def billing_ledger() -> dict[str, object]:
        """What this provider charged: the oracle for the cost proofs."""
        return {"calls": billing.calls, "replays": billing.replays}

    @app.post(
        "/v1/chat/completions",
        responses={
            404: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def chat_completions(
        body: ChatCompletionRequest,
        x_mock_fault: Annotated[FaultHeader | None, Header()] = None,
        x_mock_latency_ms: Annotated[float | None, Header(ge=0)] = None,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> ChatCompletionResponse:
        if (stored := billing.replay(idempotency_key)) is not None:
            return stored
        plan = injector.draw().override(x_mock_fault, x_mock_latency_ms)
        if plan.latency_seconds > 0:
            await sleep(plan.latency_seconds)
        if (error := fault_error(plan, injector.config.retry_after_seconds)) is not None:
            raise error
        if plan.kind == "timeout":
            await sleep(injector.config.hang_seconds)

        if not body.model.startswith(MODEL_PREFIX):
            raise ProviderError(
                404,
                ErrorDetail(
                    message=f"The model '{body.model}' does not exist.",
                    type="invalid_request_error",
                    code="model_not_found",
                ),
            )
        response = complete(body, created=int(clock()))
        billing.bill(idempotency_key, response)
        return response

    return app


app = create_app(faults=config_from_env())
