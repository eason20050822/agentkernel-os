"""Independent evidence-selection cases; no archive or pager required."""

from random import Random

import pytest

from backend.kernel.excerpt import evidence_excerpt
from backend.kernel.tokens import count_tokens


def test_a_fitting_page_is_unchanged_including_layout():
    text = "\tNorth  wall\r\n  Dew point −2.3 °C.\n"
    assert evidence_excerpt(text, "", count_tokens(text)) == text
    assert evidence_excerpt(text, "other", 200) == text


@pytest.mark.parametrize(
    ("text", "query", "budget"),
    [
        ("", "abc", 12),
        (" \t\n", "abc", 12),
        ("abc", "abc", 0),
        ("abc", "abc", -1),
        ("ABC. DEF.", "", 3),
        ("ABC. DEF.", "！？", 3),
        ("ABC. DEF.", "xyz", 3),
        ("orchard. gardener.", "ard", 4),
        ("空压机运行。设备关闭。", "空闲", 6),
        ("thermocouple2025", "thermocouple2025", 3),
        ("禁止进入。", "进入", 2),
        ("禁止自动重启。", "自动重启", 5),
        ("试验压力不低于 35 kPa。", "试验压力", 8),
        ("压强不得超过12.75千帕。", "压强", 10),
        ("Calibration must not exceed 1.25 kPa.", "calibration", 10),
        ("Alarm must never be silenced.", "silenced", 4),
    ],
)
def test_no_safe_evidence(text, query, budget):
    assert evidence_excerpt(text, query, budget) == ""


def test_repetition_does_not_outvote_distinct_terms():
    fact = "South pump flow must not exceed 17.25 L/min."
    text = "Pump pump pump pump. " * 40 + fact + " Pump flow. " * 40
    query = "PUMP " * 20 + "south flow"
    assert evidence_excerpt(text, query, count_tokens(fact) + 3) == fact


def test_single_complete_match_beats_two_isolated_terms():
    fact = "Saffron irrigation is paused."
    text = "Saffron. Irrigation. " + fact + " " + "Notes. " * 60
    assert evidence_excerpt(text, "saffron irrigation", count_tokens(fact)) == fact


def test_nfkc_and_han_matching_preserve_original_text():
    fact = "“ＡＣ泵回流压力不得低于０.８５兆帕。”"
    text = "泵压力已记录。" * 50 + fact + "回流待复核。" * 50
    assert evidence_excerpt(text, "ac 回流压力", count_tokens(fact)) == fact


def test_different_lines_can_jointly_supply_the_evidence():
    lines = "[info] cellar ７\r\n\r\n  [warn] humidity\t= 81.5 %"
    text = "check complete\n" * 20 + lines + "\nall quiet\n" * 20
    assert evidence_excerpt(text, "cellar humidity", count_tokens(lines)) == lines


def test_log_label_and_comparison_keep_their_values():
    record = "Exhaust gate:\r\n  state != OPEN"
    text = "idle\n" * 90 + record + "\nidle" * 90
    assert evidence_excerpt(text, "exhaust", count_tokens(record)) == record


def test_disjoint_hits_must_never_be_stitched():
    first = "Walnut: do not soak."
    second = "Plum: soak for 2 h."
    text = first + " Pending. " * 100 + second
    assert evidence_excerpt(text, "walnut plum", 12) in (first, second)


def test_single_han_keyword_and_stable_first_match():
    assert evidence_excerpt("东谷。西谷。", "谷", 3) == "东谷。"


def test_short_log_record_fits_exactly():
    assert evidence_excerpt("unrelated\nOK\nunrelated", "ok", 1) == "OK"


def test_oversized_sentence_uses_a_whole_clause():
    clause = "chamber B must not exceed 1,250.50 Pa;"
    text = "notes " * 80 + "; " + clause + " notes" * 80
    assert evidence_excerpt(text, "CHAMBER b", count_tokens(clause)) == clause


@pytest.mark.parametrize(
    ("prefix", "fact", "query", "suffix"),
    [
        ("杂" * 5000, "冷凝器压力不得超过12.75千帕", "冷凝器压力", "杂" * 5000),
        ("无关内容" * 700, "阈值不能超过3.5毫秒", "阈值", "另有说明" * 700),
        ("log " * 3000, "Calibration must not exceed 1.25 kPa", "calibration", " log" * 3000),
        ("item " * 2500, "rack_23 burst is 4.125 Gbit/s", "rack burst", " item" * 2500),
        ("普通 " * 250, "别针尺寸 = 3.5 毫米", "别针尺寸", " 普通" * 250),
        ("1 " * 200, "threshold 17 m/s", "threshold", " 2" * 200),
    ],
)
def test_long_unpunctuated_input_retains_a_local_fact(prefix, fact, query, suffix):
    text = prefix + fact + suffix
    assert evidence_excerpt(text, query, count_tokens(fact)) == fact


def test_a_window_cannot_jump_over_an_oversized_identifier():
    assert evidence_excerpt("x" * 250_000, "x", 120) == ""
    text = "amber " + "x" * 40_000 + " cedar blue"
    assert evidence_excerpt(text, "amber cedar blue", 6) == "cedar blue"


def test_no_quadratic_rescoring_on_repeated_terms(monkeypatch):
    import backend.kernel.excerpt as module

    text = "oak " * 25_000 + "elm" + " oak" * 25_000
    scanned = 0

    def measured(value):
        nonlocal scanned
        scanned += len(value)
        return count_tokens(value)

    monkeypatch.setattr(module, "count_tokens", measured)
    result = module.evidence_excerpt(text, "oak elm", 8000)
    assert "elm" in result and "oak" in result
    assert count_tokens(result) <= 8000
    assert scanned <= 5 * len(text)


def test_mixed_boundaries_always_return_an_original_slice_under_budget():
    rng = Random(402)
    parts = [
        "A9_123",
        "北区",
        "温度",
        " -12.50 °C",
        " 42",
        "拒绝",
        "not ",
        "etc.",
        "ß",
        "０",
        "千帕",
        "🚲",
        "。",
        "    ",
        "\r\n",
        "；",
        "?",
        "，",
        ",",
        "!",
        "\t",
    ]
    for _ in range(250):
        text = "".join(rng.choices(parts, k=60))
        budget = rng.randint(1, 45)
        query = "温度 A9_123 北区 42 not"
        result = evidence_excerpt(text, query, budget)
        assert result in text
        assert count_tokens(result) <= budget
        assert evidence_excerpt(text, query, budget) == result
