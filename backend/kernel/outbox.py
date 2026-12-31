"""Two local commits around an external operation. No network I/O under a DB lock.

This is an outbox, not XA. Only the receiver can fence a packet already in
flight. Unknown outcomes for an uncooperative tool require human adjudication.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Literal

from pydantic import Field, model_validator

from ..models import Contract, Key, Step
from .intent_log import (
    AMBIGUOUS,
    PREPARED,
    RECONCILING,
    StaleFence,
    delivery_action,
    pending_effects,
)
from .journal import Doc, IntegrityError, digest_json
from .side_effects import Dispatch, Proof, SideEffectAdapter, command
from .store import EventStore, WriteBatch
from .tools import ToolError


class WorkerKilled(RuntimeError):
    """A recoverable loss injected at a named fault boundary."""


class ReviewRequired(RuntimeError):
    """Stop the DAG and quarantine all its unresolved writes after sibling drain."""


def identity(row: Doc) -> Doc:
    return {key: row[key] for key in ("idempotency_key", "fencing_token", "request_hash")}


def suspend(tx: WriteBatch, reason: str) -> None:
    """Atomically revoke ALL still-open claims, including cancelled parallel siblings."""
    for key, row in pending_effects(tx.state).items():
        if row["phase"] != AMBIGUOUS:
            tx.append(AMBIGUOUS, key, {**identity(row), "reason": reason})
    tx.append("run.suspended", payload={"reason": reason})


def terminate(tx: WriteBatch, kind: str, **payload) -> None:
    """Never hide an uncertain write under an ordinary failure/cancellation."""
    state = tx.state
    if state.get("side_effects") and pending_effects(state):
        if state["status"] != AMBIGUOUS:
            suspend(tx, payload["reason"])
        # An operator confirms what happened at the receiver. This does not
        # revoke a user cancellation or authorize a failed DAG to run again.
        if "stop_after_review" not in state:
            tx.append("run.stop_requested", payload={"terminal": kind, **payload})
    else:
        tx.append(kind, payload=payload)


class Review(Contract):
    """A trusted operator's attestation. No external refund or retry is implicit."""

    decision: Literal["CONFIRMED", "COMPENSATED", "NOT_APPLIED"]
    actor: Key
    evidence_ref: Key
    fencing_token: int = Field(strict=True, gt=0)
    output: str | None = Field(default=None, max_length=16384)

    @model_validator(mode="after")
    def validate_receipt(self) -> Review:
        if self.decision == "CONFIRMED":
            if not self.output or not self.output.strip():
                raise ValueError("confirmation requires the actual external receipt")
        elif self.output is not None:
            raise ValueError("a closed operation cannot publish a receipt")
        return self


def resolve(store: EventStore, run_id: str, step: str, review: Review) -> str:
    """Record an audited resolution. Resume separately, only once the queue is clear."""
    store.require_durable_writes()
    with store.edit(run_id) as tx:
        state = tx.state
        row = pending_effects(state).get(step)
        if (
            state["status"] != AMBIGUOUS
            or not row
            or row["phase"] != AMBIGUOUS
            or row["fencing_token"] != review.fencing_token
        ):
            raise StaleFence("stale or missing review")
        data = {**identity(row), "review": review.model_dump(exclude={"output"})}
        if review.decision == "CONFIRMED":
            tx.append(
                "tool.completed",
                step,
                {
                    **data,
                    "effect_key": row["idempotency_key"],
                    "output": review.output,
                    "source": "manual",
                    "attempt": row["attempt"],
                    "overridden": False,
                },
            )
        else:
            tx.append("SIDE_EFFECT_CLOSED", step, {**data, "decision": review.decision})
        if not pending_effects(tx.state):
            if stop := tx.state.get("stop_after_review"):
                request = tx.event(stop["seq"])["payload"]
                tx.append(
                    stop["terminal"],
                    payload={k: v for k, v in request.items() if k != "terminal"},
                )
            elif any(
                s.get("outbox", {}).get("phase") in {"COMPENSATED", "NOT_APPLIED"}
                for s in tx.state["steps"].values()
            ):
                tx.append("run.cancelled", payload={"reason": "review_closed"})
            else:
                tx.append("run.reviewed", payload={"reason": "receipts_confirmed"})
        return tx.state["status"]


class Outbox:
    def __init__(
        self,
        store: EventStore,
        adapter: SideEffectAdapter,
        *,
        before_commit: Callable[[Dispatch], None] | None = None,
    ):
        self.store = store
        self.adapter = adapter
        self.before_commit = before_commit

    def prepare(self, run_id: str, step: Step, inputs: dict[str, str]) -> tuple[Dispatch, str]:
        """Commit an intent before returning a send permit. Recovery reclaims a new epoch."""
        if not step.side_effect or not self.adapter.destination.strip():
            raise ValueError("missing side effect policy or destination")
        body = command(self.adapter.destination, step, inputs)
        self.store.require_durable_writes()
        with self.store.edit(run_id) as tx:
            state = tx.state
            if state.get("side_effects", {}).get(step.key) != step.side_effect:
                raise IntegrityError("policy mismatch")
            prior = state["steps"][step.key].get("outbox")
            if prior:
                if prior["phase"] == "COMMITTED" or prior["phase"] == AMBIGUOUS:
                    raise StaleFence("inactive claim")
                if prior["request_hash"] != digest_json(body):
                    raise ReviewRequired("changed_request")
                if step.side_effect == "non_idempotent":
                    raise ReviewRequired("non_idempotent")
            request = Dispatch(f"{run_id}:{step.key}:tool", tx.next_seq, body)
            attempt = prior["attempt"] + 1 if prior else 1
            action = delivery_action(step.side_effect, attempt)
            tx.append(
                PREPARED,
                step.key,
                {
                    **request.identity,
                    "policy": step.side_effect,
                    "attempt": attempt,
                    "action": action,
                },
            )
            if action == "reconcile":
                tx.append(RECONCILING, step.key, request.identity)
            tx.append(
                "tool.started",
                step.key,
                {
                    **request.identity,
                    "effect_key": request.idempotency_key,
                    "tool": step.tool,
                    "attempt": attempt,
                    "action": action,
                },
            )
            if self.before_commit:
                self.before_commit(request)
        return request, action

    @staticmethod
    def _check(proof: Proof, request: Dispatch) -> None:
        if not isinstance(proof, Proof) or not proof.matches(request):
            raise ReviewRequired("unbound_proof")

    async def dispatch(
        self,
        run_id: str,
        step: Step,
        request: Dispatch,
        action: str,
    ) -> tuple[Proof, str]:
        """Query first on recovery. Ordinary absence can never authorize a new write."""
        self.store.check_dispatch(run_id, step.key, request.identity, action)
        if action == "reconcile":
            proof = await self.adapter.reconcile(**request.identity)
            self._check(proof, request)
            if proof.status == "APPLIED":
                return proof, action
            if proof.status != "ABSENT_FENCED":
                raise ReviewRequired("unknown_upstream")
            with self.store.edit(run_id) as tx:
                tx.append("ABSENT_FENCED", step.key, request.identity)
            action = "fenced_send"
            self.store.check_dispatch(run_id, step.key, request.identity, action)
        proof = await self.adapter.execute(request)
        self._check(proof, request)
        return proof, action

    def commit(
        self,
        run_id: str,
        step: Step,
        request: Dispatch,
        proof: Proof,
        source: str,
        duration_ms: float,
    ) -> str:
        self._check(proof, request)
        if proof.status != "APPLIED" or proof.output is None:
            raise ReviewRequired("unknown_outcome")
        with self.store.edit(run_id) as tx:
            row = tx.state["steps"][step.key]["outbox"]
            if row["fencing_token"] != request.fencing_token or row["phase"] not in {
                PREPARED,
                RECONCILING,
            }:
                raise StaleFence("receipt superseded")
            tx.append(
                "tool.completed",
                step.key,
                {
                    **request.identity,
                    "effect_key": request.idempotency_key,
                    "output": proof.output,
                    "tool": step.tool,
                    "attempt": row["attempt"],
                    "source": source,
                    "overridden": False,
                },
                duration_ms=duration_ms,
            )
        return proof.output

    async def deliver(
        self,
        run_id: str,
        step: Step,
        inputs: dict[str, str],
        *,
        attempts: int,
        delay: Callable[[int], float],
        inject_failure: Callable[[int], bool] | None = None,
    ) -> str:
        for n in range(1, attempts + 1):
            request, action = self.prepare(run_id, step, inputs)
            start = time.perf_counter()
            try:
                if inject_failure and inject_failure(n):
                    raise ToolError("injected tool fault")
                proof, source = await self.dispatch(run_id, step, request, action)
            except (WorkerKilled, ReviewRequired, StaleFence):
                raise
            except (ToolError, OSError, asyncio.TimeoutError):
                if step.side_effect == "non_idempotent" or n == attempts:
                    raise ReviewRequired("unconfirmed_delivery") from None
                wait = delay(n)
                with self.store.edit(run_id) as tx:
                    attempt = tx.state["steps"][step.key]["outbox"]["attempt"]
                    tx.append(
                        "tool.failed",
                        step.key,
                        {
                            **request.identity,
                            "attempt": attempt,
                            "reason": "unconfirmed_delivery",
                        },
                        duration_ms=(time.perf_counter() - start) * 1000,
                    )
                    tx.append(
                        "retry.scheduled",
                        step.key,
                        {
                            "phase": "tool",
                            "attempt": attempt,
                            "reason": "unconfirmed_delivery",
                            "delay_ms": wait,
                        },
                    )
                await asyncio.sleep(wait / 1000)
                continue
            except Exception:
                # No provider messages, headers, endpoint or sensitive bodies in the journal.
                raise ReviewRequired("invalid_upstream_response") from None
            return self.commit(
                run_id, step, request, proof, source, (time.perf_counter() - start) * 1000
            )
        raise ReviewRequired("no_delivery_budget")
