"""Portable import and SQLite-to-SQLite cloning must be all-or-nothing."""

from __future__ import annotations

import copy
import sqlite3
from contextlib import closing

import pytest

from backend.kernel.vmm import VMM


def sample(db):
    vm = VMM(48, connection=db, namespace="parent")
    vm.put("system", "pin")
    vm.put("a", "alpha")
    vm.put("b", "bravo")
    db.commit()
    return vm


@pytest.mark.parametrize("portable", [True, False])
@pytest.mark.parametrize("isolation", [None, "", "IMMEDIATE"])
@pytest.mark.parametrize("outer", [True, False])
def test_late_insert_failure_does_not_leave_a_partial_clone(portable, isolation, outer):
    with closing(sqlite3.connect(":memory:", isolation_level=isolation)) as db:
        snapshot = sample(db).dump(portable=portable)
        db.execute(
            """CREATE TRIGGER stop_at_second BEFORE INSERT ON vmm_archive
               WHEN NEW.namespace='child' AND NEW.page_key='b'
               BEGIN SELECT RAISE(ABORT, 'copy interrupted'); END"""
        )
        if outer:
            db.execute("BEGIN")
            VMM(connection=db, namespace="outside").put("pending", "survives")
        with pytest.raises(sqlite3.IntegrityError, match="copy interrupted"):
            VMM.restore(snapshot, connection=db, namespace="child")
        assert db.in_transaction is outer
        assert VMM(connection=db, namespace="child").stats()["l3_pages"] == 0
        assert VMM(connection=db, namespace="parent").stats()["l3_pages"] == 2
        if outer:
            assert VMM(connection=db, namespace="outside").stats()["l3_pages"] == 1
            db.rollback()
            assert VMM(connection=db, namespace="outside").stats()["l3_pages"] == 0


@pytest.mark.parametrize("portable", [True, False])
def test_clone_preserves_ownership_of_implicit_transactions(portable):
    with closing(sqlite3.connect(":memory:", isolation_level="")) as db:
        original = sample(db)
        snapshot = original.dump(portable=portable)
        clone = VMM.restore(snapshot, connection=db, namespace="copy")
        assert db.in_transaction
        assert clone.context() == original.context()
        db.rollback()
        assert VMM(connection=db, namespace="copy").stats()["l3_pages"] == 0
        assert VMM(connection=db, namespace="parent").stats()["l3_pages"] == 2


@pytest.mark.parametrize("portable", [True, False])
def test_conflicting_or_invalid_pages_are_rejected_before_any_write(portable):
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        original = sample(db)
        snapshot = original.dump(portable=portable)
        changes = db.total_changes
        corrupted = copy.deepcopy(snapshot)
        # Keep token count, page identity and archive metadata unchanged.
        next(f for f in corrupted["frames"] if f["page"]["key"] == "a")["page"]["text"] = "omega"
        with pytest.raises(ValueError, match="differs"):
            VMM.restore(corrupted, connection=db, namespace="other")
        if portable:
            snapshot["archive"]["b"]["importance"] = -1
        else:
            snapshot["archive"]["b"] = False
        with pytest.raises(ValueError):
            VMM.restore(snapshot, connection=db, namespace="other")
        assert db.total_changes == changes


def test_portable_import_can_copy_evicted_history_without_copying_pins():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        original = VMM(5)
        original.put("system", "pin")
        original.put("note", "文档" * 200)
        original.put("alert", "故障")
        snapshot = original.dump()
        clone = VMM.restore(snapshot, connection=db, namespace="child")
        assert not db.in_transaction
        assert clone.context() == original.context()
        assert clone.recall("文档")[0].text == "文档" * 200
        reopened = VMM(connection=db, namespace="child")
        assert reopened.stats()["l3_pages"] == 2 and reopened.recall("pin") == []
