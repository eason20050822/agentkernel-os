from backend.chaos.tune_pager import CONTROL, GRID, HOLDOUT, TRAIN, evaluate, select
from backend.kernel.vmm import VMM


def test_grid_keeps_validation_separate_and_counts_each_request_once():
    assert set(TRAIN).isdisjoint(HOLDOUT)
    assert len(GRID) == len(set(GRID)) == 81
    assert VMM.retention in GRID
    sample = evaluate(CONTROL, TRAIN[:2], [128, 256])
    assert sample["probes"] == 200
    assert 0 < sample["hot_critical"] <= sample["critical"] < sample["probes"]
    assert sample["hot_critical"] <= sample["resident"] <= sample["probes"]
    assert sample["correct"] <= sample["probes"]
    assert sample == evaluate(CONTROL, TRAIN[:2], [128, 256])


def test_selection_protects_recall_and_critical_pages_before_residency():
    control = {"resident": 20, "hot_critical": 12, "correct": 45, "evictions": 35}
    hurt_recall = dict(control, resident=40, correct=44)
    hurt_critical = dict(control, resident=40, hot_critical=11)
    winner = dict(control, resident=22, evictions=20)
    tied = dict(control, resident=22, evictions=30)
    assert select(control, [hurt_critical, hurt_recall]) == control
    assert select(control, [hurt_critical, tied, winner, hurt_recall]) == winner
