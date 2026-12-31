"""Pure side-effect transitions and their compare-and-swap SQLite projection.

The event stream is authoritative. A claim and its materialized row share one
BEGIN IMMEDIATE transaction. Neither replay nor a queue read contacts a tool.
"""

from __future__ import annotations

import re
import sqlite3

PREPARED = "INTENT_PREPARED"
RECONCILING = "RECONCILING"
AMBIGUOUS = "AMBIGUOUS_SIDE_EFFECT"
PENDING = frozenset({PREPARED, RECONCILING})
CLOSED = frozenset({"COMMITTED", "COMPENSATED", "NOT_APPLIED"})
INTENT_EVENTS = frozenset({PREPARED, RECONCILING, AMBIGUOUS, "ABSENT_FENCED", "SIDE_EFFECT_CLOSED"})


class IntegrityError(RuntimeError):
    """The journal, a receipt or a materialized projection is inconsistent."""


class StaleFence(IntegrityError):
    """A superseded dispatcher, claim or review cannot write a new result."""


def delivery_action(policy: str, attempt: int) -> str:
    if attempt == 1:
        return "execute"
    if policy == "queryable":
        return "reconcile"
    if policy == "idempotent":
        return "idempotent_replay"
    raise IntegrityError("unsafe redelivery")


def pending_effects(state: dict) -> dict[str, dict]:
    return {
        key: info["outbox"]
        for key, info in state["steps"].items()
        if "outbox" in info and info["outbox"]["phase"] not in CLOSED
    }


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise IntegrityError(message)


def _match(row: dict, payload: dict) -> None:
    token = payload.get("fencing_token")
    if type(token) is not int or token != row["fencing_token"]:
        raise StaleFence("stale outbox token")
    _check(
        all(payload.get(k) == row[k] for k in ("idempotency_key", "request_hash")),
        "effect identity mismatch",
    )


def _reviewed(payload: dict, decision: str) -> bool:
    review = payload.get("review")
    return (
        isinstance(review, dict)
        and review.get("fencing_token") == payload["fencing_token"]
        and review.get("decision") == decision
        and all(
            isinstance(review.get(k), str) and bool(review[k].strip())
            for k in ("actor", "evidence_ref")
        )
    )


def _receipt(step: dict, row: dict, payload: dict, seq: int) -> None:
    phase = row["phase"]
    source = payload.get("source")
    _check(payload.get("effect_key") == row["idempotency_key"], "wrong tool effect key")
    _check(
        payload.get("attempt") == row["attempt"] == step.get("tool_attempt")
        and payload.get("overridden") is False,
        "receipt does not belong to a dispatched tool attempt",
    )
    _check(
        isinstance(payload.get("output"), str) and bool(payload["output"].strip()), "empty receipt"
    )
    if phase == AMBIGUOUS:
        _check(source == "manual" and _reviewed(payload, "CONFIRMED"), "unreviewed receipt")
    elif phase == RECONCILING:
        expected = (
            "fenced_send" if step.get("absence_token") == row["fencing_token"] else "reconcile"
        )
        _check(source == expected, "missing proof of fenced absence or bad query receipt")
    else:
        _check(phase == PREPARED, "receipt without a live claim")
        if row["attempt"] == 1:
            _check(source == "execute", "wrong receipt source")
        else:
            _check(
                row["policy"] == "idempotent" and source == "idempotent_replay",
                "unsafe replay",
            )
    step["outbox"] = {**row, "phase": "COMMITTED", "updated_seq": seq, "receipt_seq": seq}


def apply_intent(state: dict, step: dict, event: dict) -> None:
    kind, key, seq, payload = (event[k] for k in ("kind", "step", "seq_id", "payload"))
    policy = state.get("side_effects", {}).get(key)
    if not policy:
        _check(kind not in INTENT_EVENTS, "unmarked effect")
        return
    row = step.get("outbox")
    if kind == PREPARED:
        _check("start" in step and "tool" not in step, "invalid prepare boundary")
        _check(
            payload.get("idempotency_key") == f"{event['run_id']}:{key}:tool"
            and payload.get("policy") == policy
            and re.fullmatch("[0-9a-f]{64}", payload.get("request_hash", "")) is not None,
            "invalid intent identity",
        )
        _check(
            type(payload.get("fencing_token")) is int and payload["fencing_token"] == seq,
            "intent token must be the event sequence",
        )
        if row:
            _check(policy != "non_idempotent" and row["phase"] in PENDING, "unsafe repeat")
            _check(row["request_hash"] == payload["request_hash"], "request changed after prepare")
            if row["fencing_token"] >= seq:
                raise StaleFence("non-increasing fence")
        attempt = row["attempt"] + 1 if row else 1
        action = delivery_action(policy, attempt)
        _check(
            payload.get("attempt") == attempt == step.get("tool_attempt", 0) + 1
            and payload.get("action") == action,
            "outbox attempt mismatch",
        )
        step["outbox"] = {
            "idempotency_key": payload["idempotency_key"],
            "policy": policy,
            "request_hash": payload["request_hash"],
            "fencing_token": seq,
            "phase": PREPARED,
            "attempt": attempt,
            "updated_seq": seq,
            "receipt_seq": None,
        }
    elif kind in INTENT_EVENTS or kind in {"tool.started", "tool.completed"}:
        _check(row is not None, "side effect has no durable intent")
        _match(row, payload)
        phase = row["phase"]
        if kind != AMBIGUOUS and row["fencing_token"] < state["owner_epoch"]:
            raise StaleFence("prior owner cannot finalize an effect")
        if kind == AMBIGUOUS:
            _check(phase in PENDING and seq > row["fencing_token"], "unknown claim to suspend")
            # Revoke the sender. An operator must present the new review generation.
            step["outbox"] = {**row, "phase": AMBIGUOUS, "fencing_token": seq, "updated_seq": seq}
        elif kind == "SIDE_EFFECT_CLOSED":
            action = payload.get("decision")
            _check(
                phase == AMBIGUOUS
                and action in ("COMPENSATED", "NOT_APPLIED")
                and _reviewed(payload, action),
                "invalid manual closure",
            )
            step["outbox"] = {**row, "phase": action, "updated_seq": seq}
        elif kind == RECONCILING:
            _check(
                policy == "queryable" and phase == PREPARED and row["attempt"] > 1,
                "invalid reconciliation",
            )
            step["outbox"] = {**row, "phase": RECONCILING, "updated_seq": seq}
        elif kind == "ABSENT_FENCED":
            _check(
                phase == RECONCILING and step.get("absence_token") != row["fencing_token"],
                "invalid absence certificate",
            )
            step["absence_token"] = row["fencing_token"]
        elif kind == "tool.started":
            action = delivery_action(policy, row["attempt"])
            _check(
                phase == (RECONCILING if action == "reconcile" else PREPARED)
                and payload.get("attempt") == row["attempt"] == step.get("tool_attempt", 0) + 1
                and payload.get("effect_key") == row["idempotency_key"]
                and payload.get("action") == action,
                "inactive intent",
            )
        elif kind == "tool.completed":
            _receipt(step, row, payload, seq)
    elif kind in {"llm.started", "llm.completed", "step.completed"}:
        _check(
            row is not None and row["phase"] == "COMMITTED" and "tool" in step,
            "downstream work before effect commit",
        )


def persist(db: sqlite3.Connection, event: dict, old: dict | None, row: dict) -> None:
    """Exactly one row per phase change. No unconditional upsert on takeover."""
    data = {"run_id": event["run_id"], "step": event["step"], **row}
    if old is None:
        db.execute(
            """INSERT INTO side_effect_outbox
               (run_id,step,idempotency_key,policy,request_hash,fencing_token,phase,attempt,
                updated_seq,receipt_seq)
               VALUES (:run_id,:step,:idempotency_key,:policy,:request_hash,:fencing_token,
                       :phase,:attempt,:updated_seq,:receipt_seq)""",
            data,
        )
        return
    changed = db.execute(
        """UPDATE side_effect_outbox SET fencing_token=:fencing_token,phase=:phase,
                   attempt=:attempt,updated_seq=:updated_seq,receipt_seq=:receipt_seq
           WHERE run_id=:run_id AND step=:step AND idempotency_key=:idempotency_key
             AND policy=:policy AND request_hash=:request_hash
             AND fencing_token=:old_token AND phase=:old_phase AND updated_seq=:old_seq
             AND attempt=:old_attempt AND receipt_seq IS NULL""",
        {
            **data,
            "old_token": old["fencing_token"],
            "old_phase": old["phase"],
            "old_seq": old["updated_seq"],
            "old_attempt": old["attempt"],
        },
    )
    if changed.rowcount != 1:
        raise StaleFence("outbox compare-and-swap rejected")
