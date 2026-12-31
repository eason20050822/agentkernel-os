"""Pure event projection used by both the writer and offline replay.

The projection keeps receipt *pointers*. Replaying a receipt never invokes a
model or tool. Every pointer is local to a single run and resolved by seq_id.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .intent_log import (
    AMBIGUOUS,
    INTENT_EVENTS,
    IntegrityError,
    apply_intent,
    pending_effects,
)

Doc = dict[str, Any]
GENESIS = "0" * 64
FINAL = frozenset({"completed", "failed", "cancelled"})
QUIESCENT = FINAL | {AMBIGUOUS}
RUN_TRANSITIONS = {
    "run.created": ({"new"}, "pending"),
    "run.started": ({"pending"}, "running"),
    "run.crashed": ({"running"}, "crashed"),
    "run.recovered": ({"running", "crashed"}, "running"),
    "run.failed": ({"running", "crashed", "pending", AMBIGUOUS}, "failed"),
    "run.cancelled": ({"running", "crashed", "pending", AMBIGUOUS}, "cancelled"),
    "run.completed": ({"running"}, "completed"),
    "run.suspended": ({"running", "crashed"}, AMBIGUOUS),
    "run.stop_requested": ({AMBIGUOUS}, AMBIGUOUS),
    # A verified operator decision is a fresh admission, not another crash.
    "run.reviewed": ({AMBIGUOUS}, "pending"),
}


_ENCODER = json.JSONEncoder(
    ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
)


def encode(document: Any) -> str:
    return _ENCODER.encode(document)


def digest_json(encoded: str) -> str:
    """Hash the exact canonical JSON string used for the SQLite write."""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def digest(document: Any) -> str:
    return digest_json(encode(document))


def empty_state() -> Doc:
    return {
        "status": "new",
        "recoveries": 0,
        "steps": {},
        "memory": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_nano": 0,
        "baseline_nano": 0,
        "saved_tokens": 0,
    }


def apply(state: Doc, event: Doc) -> None:
    """Apply one event in seq_id order. Costs are integer nano-USD on disk."""
    kind, seq, key = event["kind"], event["seq_id"], event["step"]
    data = event["payload"]
    if kind in RUN_TRANSITIONS:
        allowed, destination = RUN_TRANSITIONS[kind]
        if state["status"] not in allowed:
            raise IntegrityError(f"invalid transition {state['status']} -> {kind}")
        if kind == "run.suspended":
            outstanding = pending_effects(state)
            if not outstanding or any(r["phase"] != AMBIGUOUS for r in outstanding.values()):
                raise IntegrityError("suspension requires a durable review queue")
        if kind == "run.stop_requested":
            if (
                data.get("terminal") not in {"run.cancelled", "run.failed"}
                or "stop_after_review" in state
                or not pending_effects(state)
            ):
                raise IntegrityError("invalid stop during review")
            state["stop_after_review"] = {"terminal": data["terminal"], "seq": seq}
        if (destination in FINAL or kind == "run.reviewed") and state.get("side_effects"):
            if pending_effects(state):
                raise IntegrityError("unresolved side effects")
            stop = state.get("stop_after_review")
            if stop and kind != stop["terminal"]:
                raise IntegrityError("review cannot override a stop")
            if state["status"] == AMBIGUOUS and kind == "run.failed" and not stop:
                raise IntegrityError("missing deferred failure")
            for field in state["side_effects"]:
                info = state["steps"].get(field, {})
                if kind == "run.completed" and "completed" not in info:
                    raise IntegrityError("incomplete side effect")
                if kind == "run.reviewed" and info.get("outbox", {}).get("phase") in {
                    "COMPENSATED",
                    "NOT_APPLIED",
                }:
                    raise IntegrityError("closed review cannot restart")
        state["status"] = destination
        if kind == "run.created":
            state["spec_hash"] = data["spec_hash"]
            if data.get("side_effects"):
                state["side_effects"] = dict(data["side_effects"])
        if kind in {"run.started", "run.recovered"} and state.get("side_effects"):
            state["owner_epoch"] = seq
        if kind == "run.recovered":
            state["recoveries"] += 1
    elif kind == "step.inherited":
        if state["status"] != "pending" or key in state["steps"]:
            raise IntegrityError("inheritance only allowed before a branch starts")
        state["steps"][key] = {"completed": seq, "output_hash": digest(data["output"])}
    elif state["status"] != "running" and not (
        (state["status"] == "crashed" and kind == AMBIGUOUS)
        or (
            state["status"] == AMBIGUOUS
            and kind in {"tool.completed", "SIDE_EFFECT_CLOSED"}
            and key in state["side_effects"]
        )
    ):
        raise IntegrityError(f"unexpected event during {state['status']}: {kind}")
    elif key:
        step = state["steps"].setdefault(key, {})
        if "completed" in step:
            raise IntegrityError(f"cannot append work to completed step {key}")
        if kind in INTENT_EVENTS or state.get("side_effects"):
            apply_intent(state, step, event)
        if kind == "step.started":
            if "start" in step:
                raise IntegrityError(f"duplicate input checkpoint for {key}")
            step["start"] = seq
        elif kind in {"tool.started", "llm.started", "commit.started"}:
            phase = kind.split(".")[0]
            step[f"{phase}_attempt"] = step.get(f"{phase}_attempt", 0) + 1
        elif kind == "llm.failed" and data.get("retryable") is False:
            # A supervisor can die before writing run.failed. Remember the first
            # permanent refusal even if another worker is still draining. Older
            # records have no retryability flag and retain their original hash.
            state.setdefault("terminal_failure", seq)
        elif kind in {"tool.completed", "llm.completed"}:
            phase = kind.split(".")[0]
            if phase in step:
                raise IntegrityError(f"duplicate effect receipt for {key}.{phase}")
            step[phase] = seq
            step[f"{phase}_hash"] = digest(data["output"])
        elif kind == "step.completed":
            if "llm" not in step or step["llm_hash"] != digest(data["output"]):
                raise IntegrityError("step output differs from its committed model receipt")
            step["completed"] = seq
            step["output_hash"] = step["llm_hash"]
    elif kind in INTENT_EVENTS:
        raise IntegrityError("missing intent step")
    if "memory_hash" in data:
        state["memory"] = {"seq_id": seq, "hash": data["memory_hash"]}
    for name in ("input_tokens", "output_tokens", "cost_nano", "baseline_nano", "saved_tokens"):
        amount = event[name]
        if type(amount) is not int or amount < 0:
            raise IntegrityError(f"invalid {name}")
        state[name] += amount
