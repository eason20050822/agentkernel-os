"""Keep the local rollback counterexample independent of the aggregate counters."""

import json
import sqlite3
from collections import Counter
from contextlib import closing

import pytest

from backend.chaos.ledger import Ledger
from backend.chaos.outbox_bench import FIRST_SEED, cases
from backend.chaos.windows import AFTER
from backend.kernel.intent_log import AMBIGUOUS
from backend.kernel.store import EventStore
from scripts.local_restore import ARCHIVE, BRANCHES, missing_intents, reproduce


@pytest.mark.stress
async def test_higher_fence_is_not_evidence_of_complete_local_history(tmp_path):
    report = await reproduce(tmp_path)
    assert report == json.loads(ARCHIVE.read_text(encoding="utf8"))
    assert report["original_orders"] == 100 and report["original_cents"] == 480919
    with Ledger(tmp_path / "primary.db") as bank:
        first = bank.snapshot()
    original = {d["key"]: (d["token"], d["cents"]) for d in first["debits"]}
    assert len(original) == 100 and sum(x[1] for x in original.values()) == 480919
    for name, group in report["branches"].items():
        expected = {
            "intact": (600, 0, 0, 73, 0, 0, 73, 27, 0),
            "old": (100, 0, 100, 100, 0, 0, 27, 73, 0),
            "advanced": (100, 8, 100, 100, 73, 342629, 100, 0, 0),
            "checked": (100, 8, 100, 0, 0, 0, 0, 0, 100),
        }[name]
        fields = (
            "restored_head",
            "probe_events",
            "missing",
            "operations",
            "duplicates",
            "extra_cents",
            "completed",
            "held",
            "blocked",
        )
        assert tuple(group[k] for k in fields) == expected
        with (
            closing(sqlite3.connect(tmp_path / f"{name}-bank.db")) as bank,
            EventStore(tmp_path / f"{name}.db") as db,
        ):
            ops = {
                k: (t, a, o, code)
                for k, t, a, o, code in bank.execute(
                    "SELECT key,token,action,outcome,code FROM operations WHERE generation=2"
                )
            }
            new = dict(bank.execute("SELECT key,cents FROM debits WHERE generation=2"))
            assert len(ops) == group["operations"] and len(new) == group["duplicates"]
            assert len(db.review_queue()) == group["held"]
            assert len(db.pending()) == group["blocked"]
            assert len(group["rows"]) == len({r[0] for r in group["rows"]}) == 100
            charged = Counter()
            for key, policy, missing, relation, outcome, extra, status in group["rows"]:
                rid = key.split(":")[0]
                assert missing == (name != "intact")
                assert status == db.replay(rid)["status"]
                events = [e["kind"] for e in db.events(rid)]
                assert events.count("tool.completed") == int(status == "completed")
                assert events.count("step.completed") == 2 * int(status == "completed")
                assert extra == new.get(key, 0)
                if name == "checked" or (name == "intact" and policy == "non_idempotent"):
                    assert key not in ops and relation is outcome is None
                    assert status == ("pending" if name == "checked" else AMBIGUOUS)
                    continue
                prior, amount = original[key]
                token, action, result, code = ops[key]
                assert result == outcome
                assert action == (
                    "reconcile" if name == "intact" and policy == "queryable" else "execute"
                )
                if name == "intact":
                    assert token > prior
                else:
                    assert token == prior + group["probe_events"]
                assert relation == ("equal" if token == prior else "higher")
                if policy == "idempotent":
                    assert outcome == "REPLAYED" and not extra
                elif name == "old":
                    assert outcome == "FENCE_REUSE" and not extra
                elif name == "advanced":
                    assert outcome == "APPLIED" and extra == amount
                    charged[policy] += 1
                else:
                    assert outcome == "FOUND" and not extra
                assert code == (409 if outcome == "FENCE_REUSE" else 200)
                assert status == (AMBIGUOUS if code == 409 else "completed")
            assert charged == (
                {"queryable": 46, "non_idempotent": 27} if name == "advanced" else {}
            )

    cohort = cases(FIRST_SEED, AFTER)
    with EventStore(tmp_path / "source.db") as db:
        assert not missing_intents(db, first, cohort)
        with pytest.raises(ValueError, match="incomplete witness"):
            missing_intents(db, {"orders": [], "debits": [], "operations": []}, cohort)
        # A matching key and token cannot excuse a different request digest.
        other = "b" * 64
        op = first["operations"][0]
        order = next(x for x in first["orders"] if x["key"] == op["key"])
        request_hash = op["request_hash"]
        op["request_hash"] = order["request_hash"] = other
        assert missing_intents(db, first, cohort) == {op["key"]}
        op["request_hash"] = order["request_hash"] = request_hash
        # The same key and digest at a different epoch still identify a different delivery.
        op["token"] = op["after_fence"] = order["high_water"] = first["debits"][0]["token"] = (
            op["token"] + 1
        )
        assert missing_intents(db, first, cohort) == {op["key"]}


def test_restore_table_counts_held_and_blocked_separately():
    report = json.loads(ARCHIVE.read_text(encoding="utf8"))
    root = ARCHIVE.parents[2]
    protocol = (root / "docs/OUTBOX_PROTOCOL.md").read_text(encoding="utf8")
    section = protocol.split('<a id="local-restore"></a>')[1].split("## 不在保证范围内")[0]
    rows = [line for line in section.splitlines() if line.startswith("| ")][2:]
    fields = ("missing", "operations", "duplicates", "extra_cents", "completed", "held", "blocked")
    for name, row in zip(BRANCHES, rows, strict=True):
        counts = report["branches"][name]
        assert [int(x.strip().replace(",", "")) for x in row.split("|")[2:-1]] == [
            counts[k] for k in fields
        ]
        assert counts["completed"] + counts["held"] + counts["blocked"] == report["original_orders"]
    for name in (
        "README.md",
        "docs/INTERVIEW_PLAYBOOK.md",
        "docs/REAL_LLM_RECOVERY_REPORT.md",
        "docs/ARCHITECTURE_AND_WALKTHROUGH.md",
    ):
        source = (root / name).read_text(encoding="utf8")
        assert "OUTBOX_PROTOCOL.md#local-restore" in source
        assert f"多扣 {report['branches']['advanced']['duplicates']} 笔" in source
