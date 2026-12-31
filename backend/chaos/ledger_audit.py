"""Replay the independent payment ledger without trusting cached balances or metrics."""

from __future__ import annotations

import re

from ..kernel.journal import encode


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def verify_ledger(snapshot: dict, *, generations: int = 2) -> dict[str, dict]:
    """Validate the closed, provisioned study workload, not arbitrary client traffic."""
    orders = {}
    for order in snapshot["orders"]:
        key = order["key"]
        require(
            key not in orders and type(order["cents"]) is int and order["cents"] > 0,
            "invalid or duplicate order",
        )
        require(order["policy"] in {"queryable", "idempotent", "non_idempotent"}, "unknown policy")
        orders[key] = {"order": order, "operations": [], "debits": [], "overwrites": 0}
    debits = snapshot["debits"]
    posted = 0
    for index, op in enumerate(snapshot["operations"], 1):
        require(op["id"] == index and op["key"] in orders, "ledger sequence or key")
        key = op["key"]
        item = orders[key]
        order = item["order"]
        prior = item["operations"]
        latest = item["debits"][-1] if item["debits"] else None
        fence = prior[-1]["after_fence"] if prior else 0
        token = op["token"]
        require(fence == op["before_fence"], "broken fence history")
        require(
            type(op["generation"]) is int
            and 1 <= op["generation"] <= generations
            and op["action"] in {"execute", "reconcile"},
            "invalid generation or verb",
        )
        require(re.fullmatch("[0-9a-f]{64}", op["request_hash"]), "invalid command digest")
        require(not prior or op["request_hash"] == prior[0]["request_hash"], "key rebound")
        if order["require_token"]:
            require(type(token) is int and token > 0, "missing remote fence")
        else:
            require(token is None, "unfenced arm sent a token")
        if token and token < fence:
            expected = "STALE_FENCE"
        elif op["action"] == "reconcile":
            require(token and order["policy"] == "queryable", "unauthorized lookup")
            expected = "FOUND" if latest else "ABSENT_FENCED"
        elif latest and order["policy"] == "idempotent":
            expected = "REPLAYED"
        else:
            expected = "APPLIED"
            if token and token == fence:
                require(prior and prior[-1]["outcome"] == "ABSENT_FENCED", "permit reused")
        require(
            op["outcome"] == expected and op["code"] == (409 if expected == "STALE_FENCE" else 200),
            "wrong upstream outcome",
        )
        require(op["after_fence"] == max(fence, token or 0), "high-water regression")
        if expected == "APPLIED":
            posted += 1
            require(posted <= len(debits), "missing payment entry")
            debit = debits[posted - 1]
            receipt = encode({"receipt": posted, "cents": order["cents"], "order": key})
            require(
                debit
                == {
                    "id": posted,
                    "cents": order["cents"],
                    "key": key,
                    "generation": op["generation"],
                    "token": token,
                    "previous": latest["id"] if latest else None,
                    "receipt": receipt,
                }
                and op["debit_id"] == posted,
                "payment entry does not match operation",
            )
            if latest and debit["generation"] < latest["generation"]:
                item["overwrites"] += 1
            item["debits"].append(debit)
        elif expected in {"REPLAYED", "FOUND"}:
            require(latest and op["debit_id"] == latest["id"], "receipt lookup mismatch")
        else:
            require(op["debit_id"] is None, "unjustified debit")
        prior.append(op)
    require(posted == len(debits), "orphan debit")
    for item in orders.values():
        order, entries, ops = item["order"], item["debits"], item["operations"]
        require(
            order["debited"] == sum(d["cents"] for d in entries)
            and order["latest"] == (entries[-1]["id"] if entries else None),
            "balance or current receipt mismatch",
        )
        require(
            order["request_hash"] == (ops[0]["request_hash"] if ops else None)
            and order["high_water"] == (ops[-1]["after_fence"] if ops else 0)
            and not order["reserved"],
            "incomplete reservation or projection mismatch",
        )
    return orders
