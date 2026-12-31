"""Named, external fault controls for the outbox study.

One physical order per case. Only the first worker is interrupted. asyncio
barriers, rather than timeout guesses, put the stale write on the intended side
of the replacement's commit. The bench uses exceptions; Study v3 kills a PID.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

from ..kernel.journal import digest_json
from ..kernel.outbox import WorkerKilled
from ..kernel.side_effects import Dispatch, Proof, command
from ..kernel.tools import Tools
from ..models import SideEffect, Step
from .ledger import DESTINATION, Ledger, Reply

Arm = Literal["standard", "v2", "v3"]
ARMS: tuple[Arm, ...] = ("standard", "v2", "v3")
CLEAN = "CLEAN"
BEFORE = "BEFORE_OUTBOX_COMMIT"
AFTER = "AFTER_UPSTREAM_BEFORE_LOCAL_COMMIT"
ZOMBIE = "ZOMBIE_STALE_WRITE"
NO_SEND = "PREPARED_NO_SEND"
WINDOWS = (CLEAN, BEFORE, AFTER, ZOMBIE)


@dataclass(frozen=True)
class Case:
    index: int
    policy: SideEffect
    cents: int
    latency_us: int
    window: str
    stall: Literal["request", "receipt"] | None = None

    @property
    def run_id(self) -> str:
        return str(self.index)

    @property
    def key(self) -> str:
        return f"{self.run_id}:pay:tool"


class Window:
    """Test-only controller. It never provides a receipt, a balance or a dedup decision."""

    def __init__(self, case: Case):
        self.case = case
        self.waiting = {i: asyncio.Event() for i in (1, 2)}
        self.release = {i: asyncio.Event() for i in (1, 2)}
        self.marks: list[str] = []

    def before_commit(self) -> None:
        if self.case.window == BEFORE:
            self.marks.append("before_commit")
            raise WorkerKilled("pay")

    async def _park(self, generation: int) -> None:
        self.marks.append(f"park_{generation}")
        self.waiting[generation].set()
        await self.release[generation].wait()
        self.marks.append(f"wake_{generation}")

    async def call(
        self,
        ledger: Ledger,
        generation: int,
        action: str,
        token: int | None,
        request_hash: str,
        body: str,
    ) -> Reply:
        """Run the actual, separate SQLite commit at the chosen fault boundary."""
        if self.case.window == NO_SEND and generation == 1:
            self.marks.append("lost_before_send")
            raise WorkerKilled("pay")
        if self.case.window == ZOMBIE and self.case.stall == "request" and generation == 1:
            await self._park(1)
        await asyncio.sleep(self.case.latency_us / 1_000_000)
        result = ledger.handle(
            action, self.case.key, token, request_hash, body, generation=generation
        )
        self.marks.append(f"{generation}.{action}.{result.outcome}")
        if self.case.window == AFTER and generation == 1:
            if result.outcome != "APPLIED":
                raise RuntimeError("no durable debit to interrupt")
            self.marks.append("lost_after_debit")
            raise WorkerKilled("pay")
        if self.case.window == ZOMBIE and self.case.stall == "receipt":
            await self._park(generation)
        return result


class Gateway:
    """Same upstream as the HTTP study, in-process transport for the large grid."""

    destination = DESTINATION

    def __init__(self, ledger: Ledger, windows: dict[str, Window], generation: int):
        self.ledger, self.windows, self.generation = ledger, windows, generation

    def before_commit(self, request: Dispatch) -> None:
        if self.generation == 1:
            self.windows[request.idempotency_key].before_commit()

    @staticmethod
    def proof(reply: Reply) -> Proof:
        if reply.code != 200 or not reply.proof:
            raise ValueError("upstream rejected the dispatch")
        return reply.proof

    async def execute(self, request: Dispatch) -> Proof:
        return self.proof(
            await self.windows[request.idempotency_key].call(
                self.ledger,
                self.generation,
                "execute",
                request.fencing_token,
                request.request_hash,
                request.body,
            )
        )

    async def reconcile(
        self, idempotency_key: str, *, fencing_token: int, request_hash: str
    ) -> Proof:
        return self.proof(
            await self.windows[idempotency_key].call(
                self.ledger,
                self.generation,
                "reconcile",
                fencing_token,
                request_hash,
                "{}",
            )
        )


def legacy_command(step: Step, inputs: dict[str, str], policy: SideEffect) -> str:
    """Only the wire format is normalized. Both baselines keep the SAME stable key."""
    marked = step.model_copy(update={"tool": "payment", "side_effect": policy})
    return command(DESTINATION, marked, inputs)


class UnfencedTools(Tools):
    """Adapter on the unchanged v2 Tools.execute interface, with no query or token."""

    def __init__(self, ledger: Ledger, windows: dict[str, Window], generation: int):
        super().__init__(0)
        self.ledger, self.windows, self.generation = ledger, windows, generation

    async def execute(self, step, inputs, *, idempotency_key, crash=False) -> str:
        self.calls += 1
        window = self.windows[idempotency_key]
        if self.generation == 1:
            # No outbox in either baseline. Stop immediately before dispatch.
            window.before_commit()
        body = legacy_command(step, inputs, window.case.policy)
        reply = await window.call(
            self.ledger, self.generation, "execute", None, digest_json(body), body
        )
        if reply.code != 200 or not reply.receipt:
            raise RuntimeError("unexpected legacy response")
        return reply.receipt
