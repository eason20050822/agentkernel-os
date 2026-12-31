"""Offline tests of the checked-in Study v3. No external traffic or inference."""

import json

import pytest

from backend.kernel.intent_log import AMBIGUOUS
from scripts.real_llm.payment_audit import analyze
from scripts.real_llm.payment_worker import PAIR_ORDER
from scripts.run_study_v3 import STUDY_V3, verify


def test_published_os_deaths_ledger_and_model_accounting():
    data = verify()
    result = data["summary"]
    assert result["method"] == "TerminateProcess"
    assert result["kills"] == len(PAIR_ORDER) == 6
    assert result["model_posts"] == 5 * 6 + 3
    assert result["gateway_posts"] == 2 * 5 + 1
    paid = result["comparisons"]
    for policy, arm in PAIR_ORDER:
        row = paid[policy][arm]
        assert row["repeated_prefix"] == 0
        assert row["debits"] == (2 if arm == "v2" and policy != "idempotent" else 1)
        assert row["debited_cents"] == row["debits"] * result["amount_cents"]
        assert row["model_posts"] == row["completed_steps"]
    assert paid["queryable"]["v3"]["operations"] == ["APPLIED", "FOUND"]
    assert paid["queryable"]["v3"]["executes"] == 1
    assert paid["non_idempotent"]["v3"]["status"] == AMBIGUOUS
    assert paid["non_idempotent"]["v3"]["review_count"] == 1
    assert paid["non_idempotent"]["v3"]["operations"] == ["APPLIED"]
    assert paid["idempotent"]["v2"]["operations"] == ["APPLIED", "REPLAYED"]
    assert "Authorization" not in STUDY_V3.read_text(encoding="utf8")
    assert not ({"port", "endpoint", "keyfile", "api_key", "token"} & data["engine"].keys())


@pytest.mark.parametrize(
    "fault",
    [
        "process_exit",
        "process_timing",
        "kill_order",
        "local_visible",
        "more_debits",
        "delivery",
        "request_header",
        "receipt",
        "different_command",
        "duplicate",
        "reordered",
        "http_body",
        "model_output",
        "timings",
        "model_sha",
        "extra_query",
        "queue_lost",
        "event_chain",
        "stale_projection",
        "stale_summary",
    ],
)
def test_payment_audit_rejects_mismatched_independent_channels(fault, tmp_path):
    data = json.loads(STUDY_V3.read_text(encoding="utf8"))
    case = data["cases"][1]
    k = case["workers"]["kill"]
    row = case["payment_proxy"][0]
    model = data["model_proxy"][0]
    if fault == "process_exit":
        k["exit"] = 0
    elif fault == "process_timing":
        k["dead_us"] = k["kill_us"] - 1
    elif fault == "kill_order":
        row["upstream_us"] = k["kill_us"] + 100
    elif fault == "local_visible":
        k["local_before"]["tool_receipts"].append({"step": "pay"})
    elif fault == "more_debits":
        case["ledger"]["debits"].append(case["ledger"]["debits"][0])
    elif fault == "delivery":
        row["delivery"] = "forwarded"
    elif fault == "request_header":
        row["headers"]["X-Fencing-Token"] = "1"
    elif fault == "receipt":
        row["response_body"] = "{}"
    elif fault == "different_command":
        row["request_body"] = "{}"
    elif fault == "duplicate":
        data["model_proxy"].append(model)
    elif fault == "reordered":
        data["cases"].reverse()
    elif fault == "http_body":
        model["response_body"] += " "
    elif fault == "model_output":
        model["output"] += "!"
    elif fault == "timings":
        model["timings"]["predicted_ms"] = 0
    elif fault == "model_sha":
        data["engine"]["sha256"] = "0" * 64
    elif fault == "extra_query":
        case["payment_proxy"].append(case["payment_proxy"][1])
    elif fault == "queue_lost":
        data["cases"][-1]["local"]["review_queue"] = []
    elif fault == "event_chain":
        case["local"]["events"][2]["event_hash"] = "0" * 64
    elif fault == "stale_projection":
        case["local"]["outbox"][0]["phase"] = "INTENT_PREPARED"
    elif fault == "stale_summary":
        data["summary"]["gateway_posts"] = -1
        bad = tmp_path / STUDY_V3.name
        bad.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
        with pytest.raises(ValueError, match="stale payment"):
            verify(bad)
        return
    with pytest.raises(ValueError):
        analyze(data)
