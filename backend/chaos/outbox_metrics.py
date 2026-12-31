"""Derive safety and latency from paired orders, not local success counters."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict

from ..kernel.intent_log import AMBIGUOUS, PREPARED, RECONCILING
from ..kernel.journal import digest
from .ledger import DESTINATION
from .ledger_audit import require, verify_ledger
from .outbox_bench import SLOTS, TASKS, cases
from .windows import AFTER, ARMS, BEFORE, CLEAN, NO_SEND, ZOMBIE, Case


def marks(case: Case, operations: list[dict]) -> list[str]:
    logs = [f"{op['generation']}.{op['action']}.{op['outcome']}" for op in operations]
    if case.window == CLEAN:
        return logs
    if case.window == BEFORE:
        return ["before_commit", *logs]
    if case.window == NO_SEND:
        return ["lost_before_send", *logs]
    if case.window == AFTER:
        return [logs[0], "lost_after_debit", *logs[1:]]
    if case.stall == "request":
        return ["park_1", *logs[:-1], "wake_1", logs[-1]]
    return [logs[0], "park_1", *logs[1:], "park_2", "wake_1", "wake_2"]


def check_trace(arm: str, trial: dict, case: Case, item: dict, request_hash: str) -> None:
    operations = item["operations"]
    require(marks(case, operations) == trial["marks"], "fault schedule differs from upstream")
    workers = trial["workers"]
    require(len(workers) == (1 if case.window == CLEAN else 2), "worker roster")
    if case.window in (AFTER, BEFORE, NO_SEND):
        require(workers[0] == "lost", "uninterrupted worker")
    if arm == "standard":
        require("local" not in trial and workers[-1] == "completed", "standard arm mixed with WAL")
        return
    record = trial["local"]
    require(re.fullmatch("[0-9a-f]{64}", record["head"]), "missing journal digest")
    events = record["events"]
    seqs = [e["seq"] for e in events]
    require(seqs == sorted(set(seqs)) and seqs[0] > 0, "duplicate or reordered local event")
    kinds = [e["kind"] for e in events]
    held = record["status"] == AMBIGUOUS
    require(
        record["status"] in (AMBIGUOUS, "completed") and record["status"] in workers,
        "unaccounted local outcome",
    )
    require(kinds[-1] == ("run.suspended" if held else "run.completed"), "terminal mismatch")
    require(kinds.count("run.recovered") == int(case.window != CLEAN), "wrong recovery count")
    require(
        kinds.count("run.crashed") == int(case.window not in (CLEAN, ZOMBIE)),
        "wrong interrupt count",
    )
    require(
        [e["step"] for e in events if e["kind"] == "step.completed"]
        == ([] if held else ["pay", "notify"]),
        "downstream ran across quarantine",
    )
    receipts = [e for e in events if e["kind"] == "tool.completed"]
    require(len(receipts) == int(not held), "receipt accounting")
    if receipts:
        require(
            receipts[0]["receipt"] in {d["id"] for d in item["debits"]},
            "local receipt has no matching debit",
        )
    claims = [e["seq"] for e in events if e["kind"] == PREPARED]
    if arm == "v2":
        require(not record["outbox"] and not claims and not held, "outbox present in v2")
        require(receipts[0]["source"] == "legacy", "legacy receipt origin")
        return
    require(len(record["outbox"]) == 1 and claims, "missing v3 intent")
    row = record["outbox"][0]
    require(
        claims == [e["token"] for e in events if e["kind"] == PREPARED], "invalid intent tokens"
    )
    require(len(claims) == kinds.count("tool.started"), "unbound tool dispatch")
    for op in operations:
        require(op["token"] == claims[0 if op["generation"] == 1 else -1], "wrong upstream epoch")
    require(
        kinds.count(RECONCILING) == sum(o["action"] == "reconcile" for o in operations),
        "unlogged or missing reconcile",
    )
    require(
        kinds.count("ABSENT_FENCED") == sum(o["outcome"] == "ABSENT_FENCED" for o in operations),
        "absence barrier mismatch",
    )
    if held:
        require(kinds.count(AMBIGUOUS) == 1 and claims[-1] < events[-2]["seq"], "review not fenced")
        final = events[-2]["seq"]
        receipt_seq = None
        token = final
    else:
        receipt = receipts[0]
        final = receipt_seq = receipt["seq"]
        token = claims[-1]
        require(
            receipt["token"] == token and receipt["attempt"] == len(claims),
            "committed stale receipt",
        )
        source = {
            "FOUND": "reconcile",
            "REPLAYED": "idempotent_replay",
            "APPLIED": "fenced_send" if "ABSENT_FENCED" in kinds else "execute",
        }
        bound = [
            o for o in operations if o["token"] == token and o["debit_id"] == receipt["receipt"]
        ]
        require(
            len(bound) == 1 and receipt["source"] == source[bound[0]["outcome"]],
            "committed receipt is not bound to the observed reply",
        )
    require(
        row
        == dict(
            run_id=case.run_id,
            step="pay",
            idempotency_key=case.key,
            policy=case.policy,
            request_hash=request_hash,
            fencing_token=token,
            phase=AMBIGUOUS if held else "COMMITTED",
            attempt=len(claims),
            updated_seq=final,
            receipt_seq=receipt_seq,
        ),
        "materialized outbox mismatch",
    )


def common(case: Case) -> bool:
    # Define the comparison cohort before execution, without looking at outcomes.
    return not (case.window in (AFTER, NO_SEND) and case.policy == "non_idempotent")


def p95(values: list[int]) -> int | None:
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def measure(record: dict, *, size: int = TASKS, slots: int = SLOTS) -> dict:
    arm = record["arm"]
    require(arm in ARMS and record["slots"] == slots, "arm or concurrency")
    workload = cases(record["seed"], record["window"], size)
    orders = verify_ledger(record["ledger"])
    require(len(orders) == len(record["trials"]) == size, "not a complete cohort")
    counts = Counter()
    times = []
    matched = []
    sequences = set()
    for case, trial in zip(workload, record["trials"], strict=True):
        require(all(trial[k] == v for k, v in asdict(case).items()), "unpaired task")
        duration = trial["elapsed_us"]
        require(
            type(duration) is int
            and duration > 0
            and 0 <= trial["admit_us"] <= record["wall_us"] - duration,
            "invalid interval",
        )
        times.append(duration)
        if common(case):
            matched.append(duration)
        item = orders[case.key]
        order = item["order"]
        ops, entries = item["operations"], item["debits"]
        request_hash = digest(
            {
                "destination": DESTINATION,
                "tool": "payment",
                "policy": case.policy,
                "evidence": f"cents={case.cents}",
                "inputs": {},
            }
        )
        require(
            order["policy"] == case.policy
            and order["cents"] == case.cents
            and order["require_token"] == int(arm == "v3")
            and (not ops or order["request_hash"] == request_hash),
            "wrong upstream contract",
        )
        check_trace(arm, trial, case, item, request_hash)
        events = trial.get("local", {}).get("events", [])
        for e in events:
            require(e["seq"] not in sequences, "local sequence reused by two orders")
            sequences.add(e["seq"])
        workers = trial["workers"]
        complete = workers.count("completed")
        held = AMBIGUOUS in workers
        queries = [op for op in ops if op["action"] == "reconcile"]
        eligible = case.policy == "queryable" and (case.window == AFTER or case.stall == "receipt")
        risky = case.window == AFTER and case.policy == "non_idempotent"
        # Count the actual latest-receipt overwrite only when the debit's predecessor
        # belongs to the newer generation. A unique local receipt is not evidence.
        counts.update(
            {
                "orders": 1,
                "completed": int(complete > 0),
                "held": int(held),
                "executions": len(ops) - len(queries),
                "lookups": len(queries),
                "debits": len(entries),
                "duplicates": max(0, len(entries) - 1),
                "duplicate_cents": max(0, order["debited"] - case.cents),
                "overwrites": item["overwrites"],
                "late_packets": int(case.stall == "request"),
                "late_receipts": int(case.stall == "receipt"),
                "remote_rejections": sum(o["outcome"] == "STALE_FENCE" for o in ops),
                "local_rejections": int(case.stall == "receipt" and workers[0] == "fenced"),
                "old_local_receipts": int(
                    case.stall == "receipt"
                    and arm != "standard"
                    and any(e["kind"] == "tool.completed" and e["attempt"] == 1 for e in events)
                ),
                "queryable_paid": int(eligible),
                "reconciled": int(eligible and any(e.get("source") == "reconcile" for e in events)),
                "idempotent_replays": sum(o["outcome"] == "REPLAYED" for o in ops),
                "absent_fenced": sum(o["outcome"] == "ABSENT_FENCED" for o in ops),
                "risky": int(risky),
                "risk_held": int(risky and held),
                "held_without_debit": int(held and not entries),
                "downstream": complete,
                "common": int(common(case)),
            }
        )
    require(record["model_calls"] == 2 * counts["downstream"], "model count vs downstream")
    return {
        **counts,
        "p95_us": p95(matched),
        "decision_p95_us": p95(times),
        "wall_us": record["wall_us"],
    }
