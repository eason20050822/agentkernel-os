"""Typed boundary for trusted, explicitly injected external tool adapters.

A status lookup must fence older deliveries atomically with reading a strongly
consistent ledger to assert ABSENT_FENCED. EVENTUAL absence is UNKNOWN.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

import httpx
from pydantic import Field, model_validator

from ..models import Contract, Step
from .journal import digest_json, encode
from .tools import ToolError


@dataclass(frozen=True)
class Dispatch:
    """One immutable request. Never include the changing token in its content hash."""

    idempotency_key: str
    fencing_token: int
    body: str

    @property
    def request_hash(self) -> str:
        return digest_json(self.body)

    @property
    def identity(self) -> dict:
        return {
            "idempotency_key": self.idempotency_key,
            "fencing_token": self.fencing_token,
            "request_hash": self.request_hash,
        }


def command(destination: str, step: Step, inputs: dict[str, str]) -> str:
    """Include every adapter-visible argument and the stable destination, never credentials."""
    return encode(
        {
            "destination": destination,
            "tool": step.tool,
            "policy": step.side_effect,
            "evidence": step.evidence,
            "inputs": inputs,
        }
    )


def headers(idempotency_key: str, fencing_token: int, request_hash: str) -> dict[str, str]:
    return {
        "Idempotency-Key": idempotency_key,
        "X-Fencing-Token": str(fencing_token),
        "X-Request-SHA256": request_hash,
    }


class Proof(Contract):
    status: Literal["APPLIED", "ABSENT_FENCED", "UNKNOWN"]
    idempotency_key: str
    fencing_token: int = Field(strict=True, ge=1)
    request_hash: str = Field(pattern="^[0-9a-f]{64}$")
    output: str | None = Field(default=None, max_length=16384)

    @model_validator(mode="after")
    def check_result(self) -> Proof:
        if self.status == "APPLIED":
            if not self.output or not self.output.strip():
                raise ValueError("missing upstream receipt")
        elif self.output is not None:
            raise ValueError("non-applied lookup returned a receipt")
        return self

    def matches(self, request: Dispatch) -> bool:
        return all(getattr(self, k) == value for k, value in request.identity.items())


class SideEffectAdapter(Protocol):
    # A deployment must keep this stable across restarts and distinct per tenant/ledger.
    destination: str

    async def execute(self, request: Dispatch) -> Proof: ...

    async def reconcile(
        self, idempotency_key: str, *, fencing_token: int, request_hash: str
    ) -> Proof: ...


class HttpSideEffects:
    """Single-hop, no client retries. The runtime, not the HTTP stack, owns redelivery."""

    def __init__(
        self,
        endpoint: str,
        destination: str,
        *,
        bearer: str | None = None,
        timeout: float = 10,
    ):
        url = httpx.URL(endpoint)
        if (
            not destination.strip()
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or (url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"})
            )
        ):
            raise ValueError("use a stable destination and a trusted HTTPS or loopback endpoint")
        self.destination = destination
        self._client = httpx.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {bearer}"} if bearer else {},
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
        )

    async def _send(self, path: str, identity: dict, body: bytes) -> Proof:
        try:
            response = await self._client.post(
                path,
                content=body,
                headers={**headers(**identity), "Content-Type": "application/json"},
            )
        except httpx.TransportError:
            raise ToolError("delivery unconfirmed") from None
        # A 404, a stale-fence rejection and a malformed 2xx are never proof of absence.
        if response.status_code != 200:
            raise ValueError("unconfirmed upstream status")
        return Proof.model_validate_json(response.content, strict=True)

    async def execute(self, request: Dispatch) -> Proof:
        return await self._send("execute", request.identity, request.body.encode())

    async def reconcile(
        self, idempotency_key: str, *, fencing_token: int, request_hash: str
    ) -> Proof:
        identity = dict(
            idempotency_key=idempotency_key, fencing_token=fencing_token, request_hash=request_hash
        )
        return await self._send("reconcile", identity, b"{}")

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> HttpSideEffects:
        return self

    async def __aexit__(self, *args) -> None:
        await self.aclose()
