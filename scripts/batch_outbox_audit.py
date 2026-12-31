"""Reconstruct both cut points from the final event and payment histories."""

from __future__ import annotations

from collections import Counter

from backend.chaos.ledger import DESTINATION
from backend.chaos.ledger_audit import require, verify_ledger
from backend.chaos.outbox_bench import cases
from backend.chaos.windows import AFTER
from backend.kernel.intent_log import AMBIGUOUS, PREPARED, RECONCILING
from backend.kernel.journal import digest


def fingerprint(heads, claims, debits, operations) -> str:
    return digest([sorted(heads), sorted(claims), debits, operations])


def check_cut(cut, row, generation, held):
    heads, claims = [], []
    for i, log in enumerate(row["local"]):
        prefix = [e for e in log["events"] if e["seq"] <= cut["last_seq"]]
        kinds = [e["kind"] for e in prefix]
        require(kinds and kinds[-1] in ("run.suspended", "tool.started"), "wrong cut")
        require("tool.completed" not in kinds and "step.completed" not in kinds, "receipt at cut")
        suspended = kinds[-1] == "run.suspended"
        require(kinds.count("run.recovered") == generation - 1, "wrong takeover count")
        heads.append((str(i), AMBIGUOUS if suspended else "running", prefix[-1]["seq"]))
        if row["arm"] == "v3":
            phase = [e for e in prefix if e["kind"] in (PREPARED, RECONCILING, AMBIGUOUS)][-1]
            token = phase["seq"] if suspended else phase["token"]
            claims.append((str(i), phase["kind"], token))
    debits, ops = (
        [v for v in row["ledger"][name] if v["generation"] <= generation]
        for name in ("debits", "operations")
    )
    require(
        cut["last_seq"] == max(h[2] for h in heads)
        and len(ops) == cut["bank_calls"] == generation * len(heads) - held
        and sum(h[1] == AMBIGUOUS for h in heads) == cut["held"] == held
        and fingerprint(heads, claims, debits, ops) == cut["digest"],
        "cut does not match final history",
    )


def check_batch(row: dict, size: int, platform: str) -> Counter:
    orders = verify_ledger(row["ledger"], generations=3)
    require(row["arm"] in ("v2", "v3") and len(orders) == size, "invalid batch")
    v3 = row["arm"] == "v3"
    counts = Counter(orders=size, kills=2, duplicates=0, held=0, queries=0)
    seen = set()
    for c, local in zip(cases(row["seed"], AFTER, size), row["local"], strict=True):
        account = orders[c.key]
        order = account["order"]
        ops = account["operations"]
        manual = v3 and c.policy == "non_idempotent"
        query = v3 and c.policy == "queryable"
        later = "FOUND" if query else "REPLAYED" if c.policy == "idempotent" else "APPLIED"
        expected = ["APPLIED"] if manual else ["APPLIED", later, later]
        body = {
            "tool": "payment",
            "policy": c.policy,
            "evidence": f"cents={c.cents}",
            "inputs": {},
            "destination": DESTINATION,
        }
        require(
            order["request_hash"] == digest(body)
            and order["cents"] == c.cents
            and order["policy"] == c.policy
            and order["require_token"] == int(v3)
            and [o["generation"] for o in ops] == list(range(1, len(expected) + 1))
            and [o["outcome"] for o in ops] == expected,
            "wrong account or execution after recovery",
        )
        events = local["events"]
        kinds = [e["kind"] for e in events]
        seqs = [e["seq"] for e in events]
        require(not seen.intersection(seqs) and seqs == sorted(set(seqs)), "ambiguous event order")
        seen.update(seqs)
        require(
            "run.crashed" not in kinds
            and kinds.count("tool.started") == len(expected)
            and kinds.count("run.recovered") == (1 if manual else 2)
            and kinds.count(RECONCILING) == 2 * query
            and kinds.count(AMBIGUOUS) == int(manual)
            and [e["step"] for e in events if e["kind"] == "step.completed"]
            == ([] if manual else ["pay", "notify"]),
            "wrong recovery or downstream work",
        )
        if v3:
            claims = [e["seq"] for e in events if e["kind"] == PREPARED]
            (current,) = local["outbox"]
            require(
                claims == [o["token"] for o in ops]
                and current["phase"] == (AMBIGUOUS if manual else "COMMITTED")
                and current["fencing_token"] == (seqs[-2] if manual else claims[-1])
                and current["idempotency_key"] == c.key
                and current["request_hash"] == order["request_hash"],
                "fence mismatch",
            )
        else:
            require(not local["outbox"] and PREPARED not in kinds, "marked baseline")
        receipts = [e for e in events if e["kind"] == "tool.completed"]
        if manual:
            require(
                local["status"] == AMBIGUOUS and not receipts and kinds[-1] == "run.suspended",
                "unsafe resume",
            )
        else:
            (receipt,) = receipts
            source = "reconcile" if query else "idempotent_replay" if v3 else "legacy"
            require(
                local["status"] == "completed"
                and kinds[-1] == "run.completed"
                and receipt["source"] == source
                and receipt["attempt"] == 3
                and receipt.get("token") == ops[-1]["token"]
                and receipt["receipt"] == order["latest"],
                "wrong final receipt",
            )
        counts.update(
            held=int(manual),
            queries=2 * query,
            duplicates=len(account["debits"]) - 1,
            debits=len(account["debits"]),
            completed=int(not manual),
        )
    require(len(row["workers"]) == 3, "missing generation")
    for gen, worker in enumerate(row["workers"], 1):
        require(
            worker["pid"] > 0 and 0 < worker["notice_us"] <= worker["joined_us"], "missing process"
        )
        if gen < 3:
            require(worker["notice_us"] < worker["kill_us"] < worker["joined_us"], "kill timing")
            require(
                worker["exit"] == (-15 if platform == "Windows" else -9)
                and worker["model_calls"] == 0
                and worker["before"] == worker["after"],
                "missing process cut",
            )
            check_cut(worker["before"], row, gen, counts["held"] if gen == 2 else 0)
        else:
            require(
                worker["exit"] == 0 and worker["model_calls"] == 2 * counts["completed"],
                "unfinished batch",
            )
    return counts
