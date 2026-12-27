"""Stateless fault tape. Shared job/step/attempt coordinates get the same draw."""

from __future__ import annotations

from hashlib import blake2b
from typing import Literal

from ..models import Fault, FaultRates, Injection

Phase = Literal["tool", "llm", "commit"]
PHASES: dict[Phase, tuple[Fault, ...]] = {
    "tool": ("tool_crash",),
    "llm": ("rate_limit", "timeout", "malformed_json", "bad_gateway"),
    "commit": ("worker_kill",),
}


class Injector:
    def __init__(
        self, seed: int, rates: FaultRates | None = None, injections: tuple[Injection, ...] = ()
    ):
        self.seed = seed
        self.rates = rates or FaultRates()
        self.injections = injections

    def at(self, step: str, phase: Phase, attempt: int) -> Fault | None:
        """Forced faults win. At most one model fault is emitted per attempt."""
        for forced in self.injections:
            if forced.step == step and forced.fault in PHASES[phase] and forced.attempt == attempt:
                return forced.fault
        for kind in PHASES[phase]:
            rate = getattr(self.rates, kind, 0)
            if not rate:
                continue
            key = f"{self.seed}/{step}/{kind}/{attempt}".encode()
            draw = int.from_bytes(blake2b(key, digest_size=8).digest(), "big") / 2**64
            if draw < rate:
                return kind
        return None
