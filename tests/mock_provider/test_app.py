from collections.abc import AsyncIterator

import httpx
import pytest

from verdict.mock_provider.app import create_app

pytestmark = pytest.mark.anyio

URL = "/v1/chat/completions"
NOW = 1_796_256_000


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(clock=lambda: NOW + 0.9)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as c:
        yield c


def body(content: str = "hello there", **overrides: object) -> dict[str, object]:
    return {"model": "mock-1", "messages": [{"role": "user", "content": content}], **overrides}


async def test_health(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_completion_shape(client: httpx.AsyncClient) -> None:
    r = await client.post(URL, json=body())
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "chat.completion"
    assert data["model"] == "mock-1"
    assert data["created"] == NOW
    assert data["id"].startswith("chatcmpl-")
    assert data["choices"] == [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "echo: hello there"},
            "finish_reason": "stop",
        }
    ]
    assert data["usage"] == {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}


async def test_prompt_counts_all_messages_and_reply_echoes_last_user_message(
    client: httpx.AsyncClient,
) -> None:
    messages = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "an answer"},
        {"role": "user", "content": "second  question\nnow"},
    ]
    data = (await client.post(URL, json={"model": "mock-1", "messages": messages})).json()
    assert data["choices"][0]["message"]["content"] == "echo: second question now"
    assert data["usage"]["prompt_tokens"] == 9
    assert data["usage"]["completion_tokens"] == 3


async def test_max_tokens_truncates_with_length_reason(client: httpx.AsyncClient) -> None:
    data = (await client.post(URL, json=body("a b c d e", max_tokens=2))).json()
    assert data["choices"][0]["message"]["content"] == "echo: a b"
    assert data["choices"][0]["finish_reason"] == "length"
    assert data["usage"]["completion_tokens"] == 2


async def test_max_tokens_exactly_reached_is_stop(client: httpx.AsyncClient) -> None:
    data = (await client.post(URL, json=body("a b", max_tokens=2))).json()
    assert data["choices"][0]["finish_reason"] == "stop"


async def test_same_validated_request_gets_same_id(client: httpx.AsyncClient) -> None:
    ids = [
        (await client.post(URL, json=payload)).json()["id"]
        for payload in (body(), body(temperature=1), body(temperature=1.0, max_tokens=None))
    ]
    assert len(set(ids)) == 1
    other = (await client.post(URL, json=body(temperature=0.5))).json()["id"]
    assert other != ids[0]


async def test_unknown_model_is_404_in_openai_error_format(client: httpx.AsyncClient) -> None:
    r = await client.post(URL, json=body(model="gpt-x"))
    assert r.status_code == 404
    assert r.json() == {
        "error": {
            "message": "The model 'gpt-x' does not exist.",
            "type": "invalid_request_error",
            "code": "model_not_found",
        }
    }


@pytest.mark.parametrize(
    ("payload", "error_type", "loc"),
    [
        (body(temperature=3), "less_than_equal", ["body", "temperature"]),
        (body(temperature="0.5"), "float_type", ["body", "temperature"]),
        (body(temprature=0.2), "extra_forbidden", ["body", "temprature"]),
        (body(max_tokens=0), "greater_than", ["body", "max_tokens"]),
        ({"model": "mock-1", "messages": []}, "too_short", ["body", "messages"]),
        (
            body(messages=[{"role": "tool", "content": "x"}]),
            "literal_error",
            ["body", "messages", 0, "role"],
        ),
        (body(messages=[{"role": "system", "content": "x"}]), "value_error", ["body"]),
    ],
)
async def test_invalid_request_is_422(
    client: httpx.AsyncClient, payload: dict[str, object], error_type: str, loc: list[object]
) -> None:
    r = await client.post(URL, json=payload)
    assert r.status_code == 422
    assert {"type": error_type, "loc": loc} in [
        {"type": e["type"], "loc": e["loc"]} for e in r.json()["detail"]
    ]


async def test_body_that_is_not_json_is_422(client: httpx.AsyncClient) -> None:
    r = await client.post(URL, content=b"not json", headers={"content-type": "application/json"})
    assert r.status_code == 422


def billing_client(honor_idempotency: bool) -> httpx.AsyncClient:
    app = create_app(clock=lambda: NOW, honor_idempotency=honor_idempotency)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock")


async def test_every_success_is_billed() -> None:
    async with billing_client(honor_idempotency=False) as c:
        for _ in range(2):
            await c.post(URL, json=body(), headers={"Idempotency-Key": "k"})
        ledger = (await c.get("/v1/billing")).json()

    assert len(ledger["calls"]) == 2  # a provider without idempotency charges twice
    assert ledger["calls"][0] == {
        "idempotency_key": "k",
        "model": "mock-1",
        "prompt_tokens": 2,
        "completion_tokens": 2,
    }


async def test_errors_are_not_billed() -> None:
    async with billing_client(honor_idempotency=False) as c:
        await c.post(URL, json=body(), headers={"X-Mock-Fault": "503"})
        await c.post(URL, json=body(model="gpt-x"))  # 404
        ledger = (await c.get("/v1/billing")).json()

    assert ledger["calls"] == []


async def test_an_idempotent_repeat_is_replayed_and_not_billed() -> None:
    async with billing_client(honor_idempotency=True) as c:
        first = await c.post(URL, json=body(), headers={"Idempotency-Key": "k"})
        again = await c.post(URL, json=body(), headers={"Idempotency-Key": "k"})
        other = await c.post(URL, json=body(), headers={"Idempotency-Key": "k2"})
        ledger = (await c.get("/v1/billing")).json()

    assert again.json() == first.json()
    assert other.status_code == 200
    assert [call["idempotency_key"] for call in ledger["calls"]] == ["k", "k2"]
    assert ledger["replays"] == 1


async def test_a_retry_after_an_error_is_processed_again() -> None:
    async with billing_client(honor_idempotency=True) as c:
        failed = await c.post(
            URL, json=body(), headers={"Idempotency-Key": "k", "X-Mock-Fault": "503"}
        )
        retried = await c.post(URL, json=body(), headers={"Idempotency-Key": "k"})
        ledger = (await c.get("/v1/billing")).json()

    assert (failed.status_code, retried.status_code) == (503, 200)  # never replayed as an error
    assert len(ledger["calls"]) == 1
