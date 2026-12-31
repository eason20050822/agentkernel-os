"""Check the public tables against the individual experiment archives."""

import hashlib
import json
import lzma
from collections import Counter
from pathlib import Path

import pytest

from backend.chaos.outbox_bench import QUERY_ONLY
from backend.chaos.windows import AFTER, CLEAN, NO_SEND, ZOMBIE
from scripts.batch_outbox import RAW as BATCH
from scripts.benchmark_outbox import SUMMARY
from scripts.gateway_failover import ARCHIVE as FAILOVER
from scripts.run_study_v3 import STUDY_V3

ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf8")


def test_receiver_discontinuity_is_not_counted_as_a_regular_recovery_round():
    data = json.loads(FAILOVER.read_text(encoding="utf8"))
    evidence = data["branches"]
    protocol = read("docs/OUTBOX_PROTOCOL.md").split('id="gateway-failover"', 1)[1]
    for name, label in (
        ("caught_up", "完整副本，标识不变"),
        ("stale", "旧副本，标识不变"),
        ("new_identity", "旧副本，显式更换标识"),
    ):
        line = next(r for r in protocol.splitlines() if r.startswith(f"| {label} |"))
        fields = ("available", "operations", "duplicates", "extra_cents", "completed", "held")
        assert [int(x.replace(",", "")) for x in line.split("|")[2:-1]] == [
            evidence[name][k] for k in fields
        ]
    stale = evidence["stale"]
    assert f"仍会多扣 {stale['duplicates']} 笔" in read("README.md")
    assert f"合计多记 {stale['extra_cents']:,} 沙箱分" in read("docs/INTERVIEW_PLAYBOOK.md")
    assert f"多记了 {stale['duplicates']} 笔" in read("docs/ARCHITECTURE_AND_WALKTHROUGH.md")
    for source in ("docs/REAL_LLM_RECOVERY_REPORT.md", "docs/OUTBOX_BENCHMARK_REPORT.md"):
        assert "OUTBOX_PROTOCOL.md#gateway-failover" in read(source)


def test_console_round_columns_match_published_totals_and_per_round_contrasts():
    dataset = json.loads(SUMMARY.read_text(encoding="utf8"))
    n = dataset["design"]["rounds"]
    for window, group in dataset["cohorts"].items():
        r = group["rounds"]
        assert r["seeds"] == sorted(set(r["seeds"])) and len(r["seeds"]) == n
        assert r["metric"] == ("decision_p95_us" if window == NO_SEND else "p95_us")
        metric = r["metric"].replace("_us", "_ms")
        for arm, values in group["arms"].items():
            assert sum(r["common"]) == values["common"]
            for k in ("duplicates", "held"):
                assert len(r[arm][k]) == n and sum(r[arm][k]) == values[k]
            timings = r[arm]["time_us"]
            assert len(timings) == n and all(type(t) is int and t > 0 for t in timings)
            assert sum(timings) / n / 1000 == pytest.approx(values[metric], abs=0.000051)
        delta = [a - b for a, b in zip(r["v3"]["time_us"], r["v2"]["time_us"], strict=True)]
        slow = group["sensitivity"]
        assert sum(d > 0 for d in delta) == slow["slower_rounds"]
        assert abs(delta[r["seeds"].index(slow["max_abs_gap_seed"])]) == max(map(abs, delta))
        assert sum(delta) / n / 1000 == pytest.approx(
            group["paired"]["v2"][metric]["delta"], abs=0.000051
        )


def test_selected_zombie_orders_explain_both_ends_of_the_fence():
    cohort = json.loads(SUMMARY.read_text(encoding="utf8"))["cohorts"][ZOMBIE]
    assert [r["seed"] for r in cohort["races"]] == cohort["rounds"]["seeds"]
    for race in cohort["races"]:
        for i, cut in enumerate(("request", "receipt")):
            a, b = race["v2"][cut], race["v3"][cut]
            assert a["index"] == b["index"] == i
            assert a["cents"] == b["cents"] == b["debited"]
            assert a["debited"] == b["debited"] * 2
            assert a["latest"] != a["accepted"] and b["latest"] == b["accepted"]
            assert b["worker1"] == "fenced" and b["attempt"] == 2
            assert all(op["token"] is None for op in a["operations"])
            ops = b["operations"]
            if cut == "request":
                assert [op["outcome"] for op in ops] == ["ABSENT_FENCED", "APPLIED", "STALE_FENCE"]
                assert (
                    ops[2]["code"] == 409 and ops[2]["token"] < ops[0]["token"] == ops[1]["token"]
                )
            else:
                assert [op["outcome"] for op in ops] == ["APPLIED", "FOUND"]
                assert a["attempt"] == 1 and ops[0]["token"] < ops[1]["token"]
                assert ops[0]["debit_id"] == ops[1]["debit_id"] == b["accepted"]


def test_readme_and_interview_do_not_mix_initial_and_final_capture():
    groups = json.loads(SUMMARY.read_text(encoding="utf8"))["cohorts"]
    data = groups[AFTER]
    section = read("README.md").split("## v3 ·", 1)[1].split("## 本机 Qwen", 1)[0]
    discussion = read("docs/INTERVIEW_PLAYBOOK.md")
    for arm, label in (
        ("standard", "Standard-Retry"),
        ("v2", "v2 未标记工具路径"),
        ("v3", "v3 副作用围栏"),
    ):
        row = next(line for line in section.splitlines() if line.startswith(f"| {label} |"))
        cells = [s.strip().replace("**", "") for s in row.split("|")[2:-1]]
        totals = data["arms"][arm]
        assert cells == [
            *(
                f"{totals[k]:,}"
                for k in ("debits", "duplicates", "reconciled", "held", "completed")
            ),
            f"{totals['p95_ms']:.2f} ms",
        ]
    for piece in (section, discussion):
        assert f"{data['arms']['v3']['completion_pct']:.2f}%" in piece
        for key in ("reconciled", "held", "completed"):
            assert f"{data['arms']['v3'][key]:,}" in piece
        assert f"{groups[ZOMBIE]['arms']['v2']['overwrites']:,}" in piece
        assert f"{groups[NO_SEND]['arms']['v3']['held_without_debit']:,}" in piece
        for cohort in (AFTER, CLEAN, QUERY_ONLY):
            interval = groups[cohort]["paired"]["v2"]["p95_ms"]
            point, low, high = (
                f"{interval[k]:+.2f}".replace("-", "−") for k in ("delta", "low", "high")
            )
            assert f"{point} ms（95% 区间 {low} 至 {high} ms）" in piece.replace("**", "")
        for name in (CLEAN, AFTER):
            batch = groups[name]["batch_origin_ms"]["paired"]["v2"]["delta"]
            assert ("多" if batch > 0 else "少") + f" {abs(batch):.2f} ms" in piece


def test_public_study_figures_come_from_the_same_kill_and_ledger():
    study = json.loads(STUDY_V3.read_text(encoding="utf8"))
    q = study["summary"]["comparisons"]["queryable"]
    for path, begin, end in (
        ("README.md", "## v3 ·", "## 本机 Qwen"),
        ("docs/INTERVIEW_PLAYBOOK.md", "### Q34", "### Q35"),
    ):
        section = read(path).split(begin, 1)[1].split(end, 1)[0]
        assert study["summary"]["method"] in section
        for arm in ("v2", "v3"):
            assert f"{q[arm]['debited_cents']:,}" in section
            assert f"{q[arm]['kill_gap_ms']:.3f}" in section
            idem = study["summary"]["comparisons"]["idempotent"][arm]
            assert idem["executes"] == 2 and idem["debits"] == 1
            assert " → ".join(idem["operations"]) in section
        assert "沙箱" in section


def test_repeated_kill_table_counts_bank_requests_separately_from_effects():
    protocol = read("docs/OUTBOX_PROTOCOL.md").split('id="batch-kill"', 1)[1]
    assert hashlib.sha256(BATCH.read_bytes()).hexdigest() in protocol
    groups = {"v2": Counter(), "v3": Counter()}
    with lzma.open(BATCH, "rt", encoding="utf8") as raw:
        meta = json.loads(next(raw))
        for _ in range(meta["rounds"] * len(groups)):
            row = json.loads(next(raw))
            counts = groups[row["arm"]]
            bank = row["ledger"]
            counts.update(op["outcome"] for op in bank["operations"])
            counts.update(run["status"] for run in row["local"])
            counts.update(
                calls=len(bank["operations"]),
                extra=len(bank["debits"]) - len(bank["orders"]),
                cents=sum(d["cents"] for d in bank["debits"]),
                kills=sum(w["exit"] < 0 for w in row["workers"]),
            )
    for arm, counts in groups.items():
        row = next(line for line in protocol.splitlines() if line.startswith(f"| {arm} |"))
        assert [int(x.strip().replace(",", "")) for x in row.split("|")[2:-1]] == [
            counts[k]
            for k in (
                "calls",
                "FOUND",
                "REPLAYED",
                "APPLIED",
                "extra",
                "completed",
                "AMBIGUOUS_SIDE_EFFECT",
            )
        ]
        assert f"{counts['cents']:,} 沙箱分" in protocol
        for source in ("README.md", "docs/INTERVIEW_PLAYBOOK.md"):
            assert f"{arm} 多扣 {counts['extra']:,} 笔" in read(source)
    kills = sum(c["kills"] for c in groups.values())
    assert f"强杀 {kills} 个进程" in read("README.md")
    assert f"{kills} 次被强杀" in protocol


def test_holdout_and_original_are_reported_separately_in_the_short_summaries():
    # Both generated reports are themselves checked against the event archives.
    def field(report, title, row, column):
        section = report.split(title + "\n", 1)[1]
        entry = next(line for line in section.splitlines() if line.startswith(f"| {row} |"))
        return entry.strip("|").split("|")[column].strip()

    primary = read("docs/OUTBOX_BENCHMARK_REPORT.md")
    replica = read("docs/OUTBOX_REPLICATION.md")
    charged = "## 已入账，未交回执"
    duplicates = int(field(replica, charged, "AgentKernel v2", 3).split("/")[1])
    held = int(field(replica, charged, "AgentKernel v3", 1).split("/")[1])

    def interval(value, unit):
        point, bounds = value.replace("-", "−").split(" [")
        low, high = bounds.strip("]").split(", ")
        lower = low + ("%" if unit == "%" else "")
        return f"{point}{unit}（95% 区间 {lower} 至 {high}{unit}）"

    for path in ("README.md", "docs/INTERVIEW_PLAYBOOK.md", "docs/OUTBOX_PROTOCOL.md"):
        text = read(path)
        assert f"v2 多扣 {duplicates:,} 笔" in text and f"{held:,} 单" in text
        assert interval(field(replica, charged, "共同 P95 · ms", 2), " ms") in text
        for report, heading in ((primary, "### 无故障"), (replica, "## 无故障")):
            cost = field(report, heading, "共同 P95 相对变化 · %", 2)
            assert interval(cost, "%") in text
