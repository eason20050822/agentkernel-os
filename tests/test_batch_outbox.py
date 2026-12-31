"""Real process loss twice in one batch, disconnected from the 7B service."""

import platform
from copy import deepcopy

import pytest

from backend.chaos.outbox_bench import FIRST_SEED, TASKS, cases
from backend.chaos.windows import AFTER
from scripts.batch_outbox import batch
from scripts.batch_outbox_audit import check_batch


@pytest.mark.stress
@pytest.mark.parametrize("arm", ["v2", "v3"])
def test_entire_batch_survives_another_death_before_local_receipt(tmp_path, arm):
    row = batch(tmp_path, FIRST_SEED, arm)
    counts = check_batch(row, TASKS, platform.system())
    plan = cases(FIRST_SEED, AFTER)
    opaque = sum(c.policy == "non_idempotent" for c in plan)
    paid_twice_again = 2 * sum(c.policy != "idempotent" for c in plan)
    assert counts["duplicates"] == (paid_twice_again if arm == "v2" else 0)
    assert counts["held"] == (opaque if arm == "v3" else 0)
    assert counts["debits"] == TASKS + counts["duplicates"]
    assert counts["completed"] + counts["held"] == TASKS
    for change in (
        lambda r: r["workers"][1]["after"].update(digest="0" * 64),
        lambda r: r["workers"][0].update(exit=0),
        lambda r: r["ledger"]["debits"][0].update(cents=1),
        lambda r: r["local"][1]["events"][0].update(seq=0),
        lambda r: r["workers"][2].update(model_calls=0),
    ):
        altered = deepcopy(row)
        change(altered)
        with pytest.raises(ValueError):
            check_batch(altered, TASKS, platform.system())
