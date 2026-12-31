"""Local payment fixture with its own durable truth, deliberately separate from the kernel.

The lab provisions orders before launch. The model cannot change recipient,
amount or capability. Generation is an observer label used only for scoring
late arrivals. The service authorizes writes solely by key, body and fence.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ..kernel.journal import digest_json, encode
from ..kernel.side_effects import Proof
from ..models import SideEffect

DESTINATION = "payments-lab-v1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(
  key TEXT PRIMARY KEY, policy TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents>0),
  require_token INTEGER NOT NULL, request_hash TEXT, high_water INTEGER NOT NULL DEFAULT 0,
  reserved INTEGER NOT NULL DEFAULT 0, debited INTEGER NOT NULL DEFAULT 0, latest INTEGER
);
CREATE TABLE IF NOT EXISTS debits(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL REFERENCES orders(key), cents INTEGER NOT NULL,
  generation INTEGER NOT NULL, token INTEGER, previous INTEGER REFERENCES debits(id),
  receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operations(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL REFERENCES orders(key), action TEXT NOT NULL,
  generation INTEGER NOT NULL, token INTEGER, request_hash TEXT NOT NULL,
  code INTEGER NOT NULL, outcome TEXT NOT NULL, debit_id INTEGER REFERENCES debits(id),
  before_fence INTEGER NOT NULL, after_fence INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS debits_by_order ON debits(key,id);
CREATE INDEX IF NOT EXISTS operations_by_order ON operations(key,id);
"""


@dataclass(frozen=True)
class Order:
    key: str
    policy: SideEffect
    cents: int
    fenced: bool


@dataclass(frozen=True)
class Reply:
    code: int
    outcome: str
    event_id: int
    receipt: str | None
    proof: Proof | None

    def body(self) -> dict:
        if self.proof is not None:
            return self.proof.model_dump()
        return {"outcome": self.outcome, "receipt": self.receipt}


def read_ledger(db: sqlite3.Connection, key: str | None = None) -> dict:
    """One consistent read, usable by a separate, mode=ro process."""
    predicate = " WHERE key=?" if key is not None else ""
    params = (key,) if key is not None else ()
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    try:
        result = {}
        for table in ("orders", "debits", "operations"):
            order = "key" if table == "orders" else "id"
            result[table] = [
                dict(row)
                for row in db.execute(f"SELECT * FROM {table}{predicate} ORDER BY {order}", params)
            ]
        return result
    finally:
        db.rollback()


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        for table in ("debits", "operations"):
            for verb in ("UPDATE", "DELETE"):
                self.db.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS immutable_{table}_{verb}
                        BEFORE {verb} ON {table} BEGIN SELECT RAISE(ABORT,'immutable ledger'); END"""
                )

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *args) -> None:
        self.db.close()

    def provision(self, orders: Iterable[Order]) -> None:
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.executemany(
                "INSERT INTO orders(key,policy,cents,require_token) VALUES (?,?,?,?)",
                ((o.key, o.policy, o.cents, o.fenced) for o in orders),
            )

    def snapshot(self, key: str | None = None) -> dict:
        with self.lock:
            return read_ledger(self.db, key)

    def handle(
        self,
        action: str,
        key: str,
        token: int | None,
        request_hash: str,
        body: str,
        *,
        generation: int,
    ) -> Reply:
        """Return only after the watermark, debit, balance and audit row commit."""
        if action not in ("execute", "reconcile") or not re.fullmatch("[0-9a-f]{64}", request_hash):
            raise ValueError("invalid lab request")
        if token is not None and (type(token) is not int or not 0 < token < 2**63):
            raise ValueError("invalid token")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM orders WHERE key=?", (key,)).fetchone()
            if not row:
                raise ValueError("unprovisioned order")
            before = high = row["high_water"]
            receipt = None
            debit_id = None
            status = None
            code = 409
            if token is None and row["require_token"]:
                outcome = "MISSING_FENCE"
            elif (token or 0) < high:
                outcome = "STALE_FENCE"
            elif row["request_hash"] is not None and row["request_hash"] != request_hash:
                outcome = "KEY_CONFLICT"
            elif action == "execute" and not self._valid(body, request_hash, row["policy"]):
                outcome = "INVALID_BODY"
            elif action == "reconcile" and (row["policy"] != "queryable" or token is None):
                outcome = "UNSUPPORTED"
            elif (
                token is not None
                and token == high
                and not row["reserved"]
                and (action == "execute" and row["policy"] != "idempotent")
            ):
                outcome = "FENCE_REUSE"
            else:
                high = token or 0
                # A reconcile is a barrier, not an eventually consistent GET. An empty
                # lookup reserves this exact epoch for one subsequent execute.
                reserved = action == "reconcile" and row["latest"] is None
                self.db.execute(
                    "UPDATE orders SET high_water=?, request_hash=?, reserved=? WHERE key=?",
                    (high, request_hash, reserved, key),
                )
                code = 200
                if reserved:
                    status = outcome = "ABSENT_FENCED"
                elif row["latest"] is not None and (
                    action == "reconcile" or row["policy"] == "idempotent"
                ):
                    status = "APPLIED"
                    outcome = "FOUND" if action == "reconcile" else "REPLAYED"
                    debit_id = row["latest"]
                    receipt = self.db.execute(
                        "SELECT receipt FROM debits WHERE id=?", (debit_id,)
                    ).fetchone()[0]
                else:
                    status = outcome = "APPLIED"
                    # Preserve every actual debit. A second occurrence changes both
                    # the balance and the latest-receipt pointer even for the same key.
                    debit_id = self.db.execute(
                        "SELECT COALESCE(MAX(id),0)+1 FROM debits"
                    ).fetchone()[0]
                    receipt = encode({"receipt": debit_id, "cents": row["cents"], "order": key})
                    self.db.execute(
                        "INSERT INTO debits VALUES (?,?,?,?,?,?,?)",
                        (debit_id, key, row["cents"], generation, token, row["latest"], receipt),
                    )
                    self.db.execute(
                        "UPDATE orders SET debited=debited+cents, latest=? WHERE key=?",
                        (debit_id, key),
                    )
            event_id = self.db.execute(
                """INSERT INTO operations
                   (key,action,generation,token,request_hash,code,outcome,debit_id,before_fence,after_fence)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    key,
                    action,
                    generation,
                    token,
                    request_hash,
                    code,
                    outcome,
                    debit_id,
                    before,
                    high,
                ),
            ).lastrowid
            proof = None
            if token is not None and status:
                proof = Proof(
                    idempotency_key=key,
                    fencing_token=token,
                    request_hash=request_hash,
                    status=status,
                    output=receipt,
                )
            return Reply(code, outcome, event_id, receipt, proof)

    @staticmethod
    def _valid(body: str, request_hash: str, policy: str) -> bool:
        if digest_json(body) != request_hash:
            return False
        payload = json.loads(body)
        return (
            isinstance(payload, dict)
            and payload.get("policy") == policy
            and payload.get("tool") == "payment"
            and payload.get("destination") == DESTINATION
        )
