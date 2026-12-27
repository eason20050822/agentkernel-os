"""A provider receives a stable operation key on each retry of the same effect."""

from dataclasses import dataclass
from typing import Protocol

from ..models import Fault


@dataclass(frozen=True)
class Request:
    prompt: str
    context: str
    agent: str
    tier: str
    tool_result: str
    idempotency_key: str

    @property
    def message(self) -> str:
        return f"[{self.agent}] {self.prompt}\n\n工具证据\n{self.tool_result}"


@dataclass(frozen=True)
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    model: str


class ProviderError(RuntimeError):
    """Sanitized failure, optionally carrying billable usage from an invalid reply."""

    def __init__(
        self, kind: str, *, retryable: bool = True, input_tokens: int = 0, output_tokens: int = 0
    ):
        super().__init__(kind)
        self.kind = kind
        self.retryable = retryable
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class Provider(Protocol):
    version: str

    async def complete(self, request: Request, *, fault: Fault | None = None) -> Completion: ...

    async def aclose(self) -> None: ...
