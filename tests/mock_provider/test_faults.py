from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from pydantic import ValidationError

from verdict.mock_provider.app import create_app
from verdict.mock_provider.faults import ENV_VAR, FaultConfig, FaultInjector, config_from_env

pytestmark = pytest.mark.anyio

URL = "/v1/chat/completions"
BODY = {"model": "mock-1", "messages": [{"role": "user", "content": "hello"}]}


class FakeSleep:
    """Records requested sleeps instead of waiting."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def sleep() -> FakeSleep:
    return FakeSleep()


@pytest.fixture
async def make_client(
    sleep: FakeSleep,
) -> AsyncIterator[Callable[..., httpx.AsyncClient]]:
    """Build clients for apps with a given `FaultConfig`; all closed at teardown."""
    clients: list[httpx.AsyncClient] = []

    def make(**config: object) -> httpx.AsyncClient:
        app = create_app(faults=FaultConfig(**config), sleep=sleep)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock")
        clients.append(client)
        return client

    yield make
    for c in clients:
        await c.aclose()


async def test_default_is_a_perfect_provider(make_client, sleep: FakeSleep) -> None:
    client = make_client()
    for _ in range(20):
        assert (await client.post(URL, json=BODY)).status_code == 200
    assert sleep.calls == []


async def test_constant_latency(make_client, sleep: FakeSleep) -> None:
    client = make_client(latency_median_ms=200)
    assert (await client.post(URL, json=BODY)).status_code == 200
    assert sleep.calls == [pytest.approx(0.2)]


async def test_lognormal_latency_has_the_configured_median() -> None:
    injector = FaultInjector(FaultConfig(seed=7, latency_median_ms=800, latency_sigma=0.5))
    latencies = sorted(injector.draw().latency_seconds for _ in range(2001))
    assert latencies[1000] == pytest.approx(0.8, rel=0.1)
    assert latencies[0] < 0.4 < 1.6 < latencies[-1]  # a real spread, with a long tail


async def test_server_error_uses_the_openai_error_envelope(make_client) -> None:
    client = make_client(server_error_rate=1)
    r = await client.post(URL, json=BODY)
    assert r.status_code in (500, 503)
    assert r.json() == {
        "error": {"message": "The server had an error.", "type": "server_error", "code": None}
    }


async def test_rate_limit_is_429_with_retry_after(make_client) -> None:
    client = make_client(rate_limit_rate=1, retry_after_seconds=7)
    r = await client.post(URL, json=BODY)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "7"
    assert r.json()["error"]["code"] == "rate_limit_exceeded"


async def test_timeout_hangs_then_answers(make_client, sleep: FakeSleep) -> None:
    client = make_client(timeout_rate=1, hang_seconds=90)
    r = await client.post(URL, json=BODY)
    assert sleep.calls == [90]
    assert r.status_code == 200  # the late answer: a client that gave up still paid for it


async def test_same_seed_same_faults(make_client) -> None:
    async def statuses(seed: int) -> list[int]:
        client = make_client(seed=seed, server_error_rate=0.2, rate_limit_rate=0.2)
        return [(await client.post(URL, json=BODY)).status_code for _ in range(40)]

    first = await statuses(1)
    assert first == await statuses(1)
    assert first != await statuses(2)
    assert {200, 429} <= set(first) and set(first) & {500, 503}


def test_rates_are_respected() -> None:
    injector = FaultInjector(
        FaultConfig(seed=3, server_error_rate=0.1, rate_limit_rate=0.2, timeout_rate=0.05)
    )
    kinds = [injector.draw().kind for _ in range(10_000)]
    assert kinds.count("server_error") / 10_000 == pytest.approx(0.1, abs=0.015)
    assert kinds.count("rate_limit") / 10_000 == pytest.approx(0.2, abs=0.015)
    assert kinds.count("timeout") / 10_000 == pytest.approx(0.05, abs=0.015)


def test_rates_must_fit_in_one() -> None:
    with pytest.raises(ValidationError, match="must be <= 1"):
        FaultConfig(server_error_rate=0.6, rate_limit_rate=0.5)


@pytest.mark.parametrize(
    ("header", "status"), [("500", 500), ("503", 503), ("429", 429), ("none", 200)]
)
async def test_header_forces_a_fault(make_client, header: str, status: int) -> None:
    client = make_client()
    r = await client.post(URL, json=BODY, headers={"X-Mock-Fault": header})
    assert r.status_code == status


async def test_header_none_overrides_a_configured_fault(make_client) -> None:
    client = make_client(server_error_rate=1)
    r = await client.post(URL, json=BODY, headers={"X-Mock-Fault": "none"})
    assert r.status_code == 200


async def test_header_forces_timeout_and_latency(make_client, sleep: FakeSleep) -> None:
    client = make_client(hang_seconds=60)
    headers = {"X-Mock-Fault": "timeout", "X-Mock-Latency-Ms": "250"}
    assert (await client.post(URL, json=BODY, headers=headers)).status_code == 200
    assert sleep.calls == [pytest.approx(0.25), 60]


@pytest.mark.parametrize(
    "headers", [{"X-Mock-Fault": "418"}, {"X-Mock-Latency-Ms": "-1"}, {"X-Mock-Latency-Ms": "x"}]
)
async def test_invalid_fault_headers_are_422(make_client, headers: dict[str, str]) -> None:
    client = make_client()
    assert (await client.post(URL, json=BODY, headers=headers)).status_code == 422


def test_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_VAR, '{"seed": 5, "server_error_rate": 0.25}')
    assert config_from_env() == FaultConfig(seed=5, server_error_rate=0.25)
    monkeypatch.delenv(ENV_VAR)
    assert config_from_env() == FaultConfig()
