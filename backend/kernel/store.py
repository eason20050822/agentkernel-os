"""SQLite WAL event journal, transactional outbox and reconstructible read model.

One short write transaction can contain several events, memory images and L3
writes. Never await in a transaction. The append-only log is also the SSE
outbox, so a disconnect between commit and delivery cannot lose an event.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from ..models import ForkRequest, RunSpec
from .intent_log import AMBIGUOUS, PENDING, RECONCILING, StaleFence, delivery_action, persist
from .journal import (
    FINAL,
    GENESIS,
    Doc,
    IntegrityError,
    apply,
    digest,
    digest_json,
    empty_state,
    encode,
)
from .vmm import VMM


class MissingRun(KeyError):
    pass


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _event(row: sqlite3.Row) -> Doc:
    record = dict(row)
    record["payload"] = json.loads(record["payload"])
    return record


class WriteBatch:
    """A mutable projection that lives only as long as its write transaction."""

    def __init__(self, store: EventStore, row: sqlite3.Row):
        self.store = store
        self.db = store.db
        self.run_id = row["run_id"]
        self._projection = row["state"]
        self._state = json.loads(self._projection)
        self._open = True
        self._initial_head = row["head_seq"]
        self._accounted_changes = self.db.total_changes
        self.head_seq = row["head_seq"]
        self.head_hash = row["head_hash"]
        self.updated_ms = row["updated_ms"]
        self._next = self.db.execute("SELECT COALESCE(MAX(seq_id), 0)+1 FROM events").fetchone()[0]

    @property
    def state(self) -> Doc:
        """Read a detached view. Only applying an event may mutate the projection."""
        return json.loads(self._projection)

    def _check_open(self) -> None:
        if not self._open or not self.db.in_transaction:
            raise IntegrityError("closed or failed write batch")

    @property
    def next_seq(self) -> int:
        """Reserved by BEGIN IMMEDIATE until commit. Never send an uncommitted token."""
        self._check_open()
        return self._next

    def event(self, seq_id: int) -> Doc:
        return self.store.event(self.run_id, seq_id)

    def memory(self) -> VMM:
        self._check_open()
        image = self.store.read_image(self._state["memory"])
        return VMM.restore(image, connection=self.db)

    def append(
        self,
        kind: str,
        step: str | None = None,
        payload: Doc | None = None,
        *,
        duration_ms: float = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_nano: int = 0,
        baseline_nano: int = 0,
        saved_tokens: int = 0,
        memory: VMM | None = None,
    ) -> Doc:
        self._check_open()
        # Fail closed: even if the caller catches an exception from apply(),
        # serialization or a later INSERT, it cannot commit a partial fold.
        self._open = False
        if duration_ms < 0 or not math.isfinite(duration_ms):
            raise ValueError("invalid event duration")
        data = dict(payload or {})
        if "memory_hash" in data or "checkpoint_hash" in data:
            raise ValueError("snapshot digests are reserved")
        checkpoint = None
        if kind == "step.started":
            checkpoint = self._projection
            data["checkpoint_hash"] = digest_json(checkpoint)
        image = None
        if memory is not None:
            if memory.namespace != self.run_id:
                raise ValueError("memory belongs to a different run")
            image = encode(memory.dump(portable=False))
            data["memory_hash"] = digest_json(image)
            data["memory"] = memory.stats()
        # BEGIN IMMEDIATE holds the SQLite write lock, including MAX()+1.
        seq = self._next
        record: Doc = {
            "seq_id": seq,
            "run_id": self.run_id,
            "kind": kind,
            "step": step,
            "at_ms": max(now_ms(), self.updated_ms),
            "duration_ms": round(float(duration_ms), 3),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_nano": cost_nano,
            "baseline_nano": baseline_nano,
            "saved_tokens": saved_tokens,
            "payload": data,
            "prev_hash": self.head_hash,
        }
        previous = self._state["steps"].get(step, {}).get("outbox") if step else None
        apply(self._state, record)
        current = self._state["steps"].get(step, {}).get("outbox") if step else None
        # Serialize once per event. The same bytes back the event hash, the next
        # input checkpoint and the materialized run row at transaction commit.
        self._projection = encode(self._state)
        record["state_hash"] = digest_json(self._projection)
        record["event_hash"] = digest(record)
        self.db.execute(
            """INSERT INTO events
                (seq_id, run_id, kind, step, at_ms, duration_ms, input_tokens, output_tokens,
                 cost_nano, baseline_nano, saved_tokens, payload, state_hash, prev_hash, event_hash)
               VALUES (:seq_id,:run_id,:kind,:step,:at_ms,:duration_ms,:input_tokens,:output_tokens,
                       :cost_nano,:baseline_nano,:saved_tokens,:payload,:state_hash,:prev_hash,
                       :event_hash)""",
            {**record, "payload": encode(data)},
        )
        if current is not previous and current is not None:
            persist(self.db, record, previous, current)
            self._accounted_changes += 1
        if image is not None:
            self.db.execute("INSERT INTO memory_images VALUES (?, ?)", (seq, image))
        if checkpoint is not None:
            self.db.execute(
                "INSERT INTO checkpoints VALUES (?, ?, ?, ?)", (seq, self.run_id, step, checkpoint)
            )
        self.head_seq = seq
        self.head_hash = record["event_hash"]
        self.updated_ms = record["at_ms"]
        self._next += 1
        # Each append writes one event, occasionally a checkpoint and an
        # image. L3 writes may precede intervening eviction events. They must
        # be covered by a subsequent image before this transaction can end.
        if image is not None:
            self._accounted_changes = self.db.total_changes
        else:
            self._accounted_changes += 1 + int(checkpoint is not None)
        self._open = True
        return record

    def flush(self) -> None:
        self._check_open()
        self._open = False
        if self._accounted_changes != self.db.total_changes:
            raise IntegrityError("uncommitted changes without a memory snapshot")
        if self.head_seq == self._initial_head:
            return
        self.db.execute(
            """UPDATE runs SET state=?, status=?, head_seq=?, head_hash=?, updated_ms=?
               WHERE run_id=?""",
            (
                self._projection,
                self._state["status"],
                self.head_seq,
                self.head_hash,
                self.updated_ms,
                self.run_id,
            ),
        )


class EventStore:
    """An event store for one process. Readers may tail the WAL from another connection."""

    def __init__(self, path: str | Path = ":memory:", *, full_sync: bool = False):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._owner: ContextVar[tuple[str, int] | None] = ContextVar("run_lease", default=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL" if full_sync else "PRAGMA synchronous=NORMAL")
        self.db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        for table in ("events", "checkpoints", "memory_images"):
            for verb in ("UPDATE", "DELETE"):
                self.db.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS immutable_{table}_{verb} BEFORE {verb}
                        ON {table} BEGIN SELECT RAISE(ABORT, 'immutable journal'); END"""
                )

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def require_durable_writes(self) -> None:
        """Upgrade this writer before claiming an external write, including on reopen.

        synchronous is per connection. The NORMAL default for read-only workflows
        cannot be inherited by a sender relying on a prepared WAL intent.
        """
        with self._lock:
            if self.db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise ValueError("side effects require a file-backed WAL store")
            if self.db.execute("PRAGMA synchronous").fetchone()[0] < 2:
                self.db.execute("PRAGMA synchronous=FULL")
                if self.db.execute("PRAGMA synchronous").fetchone()[0] < 2:
                    raise IntegrityError("failed to enable durable outbox writes")

    def __enter__(self) -> EventStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _row(self, run_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise MissingRun(run_id)
        return row

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    @contextmanager
    def edit(self, run_id: str) -> Iterator[WriteBatch]:
        with self._transaction():
            row = self.db.execute(
                "SELECT run_id, state, head_seq, head_hash, updated_ms FROM runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise MissingRun(run_id)
            batch = WriteBatch(self, row)
            try:
                self._check_owner(run_id, batch._state)
                yield batch
                batch.flush()
            finally:
                batch._open = False

    @contextmanager
    def owned(self, run_id: str, epoch: int) -> Iterator[None]:
        """The scheduler copies this context into all children, including parked nodes."""
        token = self._owner.set((run_id, epoch))
        try:
            yield
        finally:
            self._owner.reset(token)

    def _check_owner(self, run_id: str, state: Doc) -> None:
        lease = self._owner.get()
        if lease and lease[0] == run_id:
            if state.get("owner_epoch") != lease[1] or state["status"] != "running":
                raise StaleFence("dispatcher generation superseded")

    def check_dispatch(self, run_id: str, step: str, identity: Doc, action: str) -> None:
        """Last local check before I/O. The receiver must also reject late packets."""
        with self._lock:
            row = self.db.execute(
                """SELECT r.state, o.*
                   FROM runs r JOIN side_effect_outbox o ON o.run_id=r.run_id
                   WHERE r.run_id=? AND o.step=? AND r.status='running'""",
                (run_id, step),
            ).fetchone()
            if not row or row["phase"] not in PENDING:
                raise StaleFence("stale dispatch")
            state = json.loads(row["state"])
            self._check_owner(run_id, state)
            info = state["steps"][step]
            claim = info["outbox"]
            token = claim["fencing_token"]
            if state["owner_epoch"] > token or any(row[k] != v for k, v in claim.items()):
                raise StaleFence("dispatch projection mismatch")
            if any(
                identity.get(k) != row[k]
                for k in ("request_hash", "fencing_token", "idempotency_key")
            ):
                raise StaleFence("not the authorized request")
            if info.get("tool_attempt") != row["attempt"]:
                raise StaleFence("missing dispatch record")
            expected = delivery_action(row["policy"], row["attempt"])
            if expected == "reconcile":
                if row["phase"] != RECONCILING:
                    raise StaleFence("reconciliation required")
                if info.get("absence_token") == token:
                    expected = "fenced_send"
            if action != expected:
                raise StaleFence("wrong dispatch action")

    def outbox(self, run_id: str) -> list[Doc]:
        with self._lock:
            return [
                dict(row)
                for row in self.db.execute(
                    "SELECT * FROM side_effect_outbox WHERE run_id=? ORDER BY updated_seq",
                    (run_id,),
                )
            ]

    def review_queue(self) -> list[Doc]:
        with self._lock:
            return [
                dict(row)
                for row in self.db.execute(
                    "SELECT * FROM side_effect_outbox WHERE phase=? ORDER BY updated_seq",
                    (AMBIGUOUS,),
                )
            ]

    def _insert(
        self,
        run_id: str,
        spec: RunSpec,
        *,
        parent_id: str | None = None,
        fork_step: str | None = None,
        fork_seq: int | None = None,
    ) -> WriteBatch:
        if spec.side_effects:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", run_id):
                raise ValueError("side effects require a header-safe run ID")
            if self.db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise ValueError("side effects require a file-backed WAL store")
        stamp = now_ms()
        self.db.execute(
            """INSERT INTO runs (run_id, parent_id, fork_step, fork_seq, title, spec,
                      created_ms, updated_ms, status, head_seq, head_hash, state)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                parent_id,
                fork_step,
                fork_seq,
                spec.title,
                encode(spec.model_dump(mode="json")),
                stamp,
                stamp,
                "new",
                0,
                GENESIS,
                encode(empty_state()),
            ),
        )
        return WriteBatch(self, self._row(run_id))

    def create(self, spec: RunSpec, *, run_id: str | None = None) -> str:
        run_id = run_id or uuid4().hex
        with self._transaction():
            batch = self._insert(run_id, spec)
            memory = VMM(spec.budget, spec.policy, connection=self.db, namespace=run_id)
            memory.put("system", spec.system, pinned=True)
            batch.append(
                "run.created",
                payload={
                    "spec_hash": digest(spec.model_dump(mode="json")),
                    "title": spec.title,
                    "step_count": len(spec.steps),
                    **({"side_effects": spec.side_effects} if spec.side_effects else {}),
                },
                memory=memory,
            )
            batch.flush()
        return run_id

    def fork(self, parent_id: str, request: ForkRequest, *, run_id: str | None = None) -> str:
        """Fork the state immediately BEFORE the selected input was prepared.

        Fully completed predecessors are inherited at zero new charge. Concurrent
        siblings still in flight at the cut have no final result and run anew.
        """
        run_id = run_id or uuid4().hex
        with self._transaction():
            parent = self._row(parent_id)
            if parent["status"] not in FINAL:
                raise ValueError("a fork needs a terminal parent")
            spec = request.apply(RunSpec.model_validate_json(parent["spec"]))
            seq, state = self.checkpoint(parent_id, request.step)
            if any("completed" not in state["steps"].get(k, {}) for k in spec.side_effects):
                raise ValueError("fork would re-execute a side effect")
            batch = self._insert(
                run_id, spec, parent_id=parent_id, fork_step=request.step, fork_seq=seq
            )
            image = self.read_image(state["memory"])
            memory = VMM.restore(image, connection=self.db, namespace=run_id)
            batch.append(
                "run.created",
                payload={
                    "spec_hash": digest(spec.model_dump(mode="json")),
                    "title": spec.title,
                    "step_count": len(spec.steps),
                    "parent_id": parent_id,
                    **({"side_effects": spec.side_effects} if spec.side_effects else {}),
                    "fork_step": request.step,
                    "fork_seq": seq,
                },
                memory=memory,
            )
            for key, info in state["steps"].items():
                if "completed" not in info:
                    continue
                original = self.event(parent_id, info["completed"])["payload"]
                result = {k: v for k, v in original.items() if k not in {"memory_hash", "memory"}}
                batch.append(
                    "step.inherited",
                    key,
                    {**result, "inherited_from": parent_id, "source_seq": info["completed"]},
                )
            batch.flush()
        return run_id

    def get(self, run_id: str) -> Doc:
        with self._lock:
            row = dict(self._row(run_id))
            row["spec"] = json.loads(row["spec"])
            row["state"] = json.loads(row["state"])
            return row

    def recent(self, limit: int = 50) -> list[Doc]:
        with self._lock:
            return [
                dict(r)
                for r in self.db.execute(
                    """SELECT run_id, title, parent_id, fork_step, status, created_ms, updated_ms, head_seq
                   FROM runs ORDER BY head_seq DESC LIMIT ?""",
                    (limit,),
                )
            ]

    def pending(self) -> list[str]:
        with self._lock:
            return [
                r[0]
                for r in self.db.execute(
                    """SELECT run_id FROM runs WHERE status IN ('running','pending','crashed')
                   ORDER BY head_seq"""
                )
            ]

    def event(self, run_id: str, seq_id: int) -> Doc:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM events WHERE seq_id=? AND run_id=?", (seq_id, run_id)
            ).fetchone()
            if row is None:
                raise IntegrityError(f"missing receipt {run_id}/{seq_id}")
            return _event(row)

    def events(self, run_id: str | None = None, *, after: int = 0, limit: int = 10000) -> list[Doc]:
        with self._lock:
            query = "SELECT * FROM events WHERE seq_id>?"
            params: list[object] = [after]
            if run_id is not None:
                query += " AND run_id=?"
                params.append(run_id)
            return [
                _event(r)
                for r in self.db.execute(query + " ORDER BY seq_id LIMIT ?", (*params, limit))
            ]

    def read_image(self, pointer: Doc) -> Doc:
        with self._lock:
            row = self.db.execute(
                "SELECT image FROM memory_images WHERE seq_id=?", (pointer["seq_id"],)
            ).fetchone()
            if row is None or digest_json(row[0]) != pointer["hash"]:
                raise IntegrityError("corrupt memory image")
            return json.loads(row[0])

    def checkpoint(self, run_id: str, step: str) -> tuple[int, Doc]:
        with self._lock:
            row = self.db.execute(
                "SELECT seq_id, state FROM checkpoints WHERE run_id=? AND step=?", (run_id, step)
            ).fetchone()
            if row is None:
                raise ValueError(f"no input checkpoint for {step}")
            data = self.event(run_id, row["seq_id"])["payload"]
            if digest_json(row["state"]) != data["checkpoint_hash"]:
                raise IntegrityError("corrupt input checkpoint")
            return row["seq_id"], json.loads(row["state"])

    @contextmanager
    def _snapshot(self) -> Iterator[None]:
        with self._lock:
            if self.db.in_transaction:
                yield
                return
            self.db.execute("BEGIN")
            try:
                yield
            finally:
                self.db.rollback()

    def replay(self, run_id: str, *, through: int | None = None) -> Doc:
        """Fold the immutable log without I/O to any model or tool."""
        with self._snapshot():
            row = self._row(run_id)
            state, previous, last = empty_state(), GENESIS, 0
            stop = row["head_seq"] if through is None else through
            for stored in self.db.execute(
                "SELECT * FROM events WHERE run_id=? AND seq_id<=? ORDER BY seq_id", (run_id, stop)
            ):
                event = _event(stored)
                last = event["seq_id"]
                actual = event.pop("event_hash")
                if event["prev_hash"] != previous or digest(event) != actual:
                    raise IntegrityError(f"event chain mismatch at {last}")
                if "checkpoint_hash" in event["payload"]:
                    if digest(state) != event["payload"]["checkpoint_hash"]:
                        raise IntegrityError(f"checkpoint mismatch at {last}")
                    self.checkpoint(run_id, event["step"])
                apply(state, event)
                if digest(state) != event["state_hash"]:
                    raise IntegrityError(f"state mismatch at {last}")
                if "memory_hash" in event["payload"]:
                    self.read_image(state["memory"])
                previous = actual
            if through is None and (
                last != row["head_seq"]
                or previous != row["head_hash"]
                or encode(state) != row["state"]
                or state["status"] != row["status"]
                or state["spec_hash"] != digest(json.loads(row["spec"]))
            ):
                raise IntegrityError("materialized run does not match the journal")
            if through is None and state.get("side_effects"):
                expected = sorted(
                    (
                        {"run_id": run_id, "step": key, **info["outbox"]}
                        for key, info in state["steps"].items()
                        if "outbox" in info
                    ),
                    key=lambda x: x["updated_seq"],
                )
                if self.outbox(run_id) != expected:
                    raise IntegrityError("outbox does not match the journal")
            return state
