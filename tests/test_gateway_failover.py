"""A broken receiver guarantee can produce another debit despite one local receipt."""

import json
import sqlite3
from collections import Counter
from contextlib import closing

import pytest

from backend.chaos.ledger import DESTINATION
from backend.kernel.intent_log import AMBIGUOUS
from scripts.gateway_failover import ARCHIVE, reproduce


@pytest.mark.stress
async def test_receiver_continuity_is_required_for_exactly_one_external_effect(tmp_path):
    actual = await reproduce(tmp_path)
    assert actual == json.loads(ARCHIVE.read_text(encoding="utf8"))
    assert len(actual["orders"]) == 100
    with closing(sqlite3.connect(tmp_path / "bank.db")) as primary:
        originals = dict(primary.execute("SELECT key, cents FROM debits"))
    assert len(originals) == 100 and sum(originals.values()) == 480919

    for name, group in actual["branches"].items():
        expected = {
            "caught_up": (100, 73, 0, 0, 73, 27),
            "stale": (50, 97, 38, 170545, 73, 27),
            "new_identity": (50, 0, 0, 0, 0, 100),
        }[name]
        keys = ("available", "operations", "duplicates", "extra_cents", "completed", "held")
        assert tuple(group[k] for k in keys) == expected
        assert (group["destination"] == DESTINATION) == (name != "new_identity")
        assert len(group["rows"]) == 100

        # Cross-check both physical ledgers without using the collector's prefix slicing.
        with closing(sqlite3.connect(tmp_path / f"{name}-bank.db")) as backup:
            charges = backup.execute("SELECT key, cents FROM debits WHERE generation=2").fetchall()
        assert len(charges) == group["duplicates"]
        assert sum(cents for _, cents in charges) == group["extra_cents"]
        assert all(originals[key] == amount for key, amount in charges)
        charged = dict(charges)
        assert len(charged) == len(charges)
        repeated = Counter()
        for key, present, log, extra, status in group["rows"]:
            policy = actual["orders"][key]["policy"]
            held = name == "new_identity" or policy == "non_idempotent"
            assert status == (AMBIGUOUS if held else "completed")
            if held:
                assert log == []
            elif present:
                assert log == (["FOUND"] if policy == "queryable" else ["REPLAYED"])
            else:
                assert log == (
                    ["ABSENT_FENCED", "APPLIED"] if policy == "queryable" else ["APPLIED"]
                )
                repeated[policy] += 1
            assert extra == (originals[key] if not held and not present else 0)
            assert extra == charged.get(key, 0)
        assert repeated == ({"queryable": 24, "idempotent": 14} if name == "stale" else {})
