"""The mock provider's own billing: what a real provider would charge, and idempotent replays.

The billing ledger is the oracle for the cost proofs (DESIGN §6.3): it counts every billed call
independently of Verdict's own ledger. Idempotency (ADR 0003, item 6) is a demonstration that
exactly-once billing needs the provider's help: with it on, a request whose `Idempotency-Key`
already has a stored response is answered from that response and not billed again.
"""

from dataclasses import dataclass, field

from verdict.mock_provider.schemas import ChatCompletionResponse


@dataclass(frozen=True)
class BilledCall:
    idempotency_key: str | None
    model: str
    prompt_tokens: int
    completion_tokens: int


@dataclass
class Billing:
    honor_idempotency: bool = False
    calls: list[BilledCall] = field(default_factory=list)
    replays: int = 0  # requests answered from a stored response, not billed
    _stored: dict[str, ChatCompletionResponse] = field(default_factory=dict)

    def replay(self, key: str | None) -> ChatCompletionResponse | None:
        """The stored response for `key`, if idempotency is on and one exists."""
        if not self.honor_idempotency or key is None or key not in self._stored:
            return None
        self.replays += 1
        return self._stored[key]

    def bill(self, key: str | None, response: ChatCompletionResponse) -> None:
        """Charge a successful completion. Only successes are stored for replay: a retry after a
        5xx is processed (and billed) again, never replayed as an error."""
        self.calls.append(
            BilledCall(
                idempotency_key=key,
                model=response.model,
                prompt_tokens=response.usage.prompt_tokens,
                completion_tokens=response.usage.completion_tokens,
            )
        )
        if self.honor_idempotency and key is not None:
            self._stored.setdefault(key, response)
