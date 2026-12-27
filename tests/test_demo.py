from backend.fleet import Fleet
from backend.kernel.durable import Runtime
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from scripts.export_demo import record


async def test_recorded_usage_costs_and_branch_evidence():
    with EventStore() as store:
        manifest, documents = await record(store, speed=0.03)
        originals = [documents[entry["run_id"]] for entry in manifest["runs"]]
        final = manifest["samples"][-1]
        assert final["submitted"] == final["completed"] == len(originals) == 15
        assert final["cost_nano"] == sum(doc["state"]["cost_nano"] for doc in originals)
        assert final["saved_tokens"] == sum(doc["state"]["saved_tokens"] for doc in originals)
        assert final["fast"] + final["strong"] == 180
        assert final["steps"] == final["memory"]["l3_pages"] == 180
        assert final["memory"]["l1_tokens"] <= final["memory"]["budget"]
        assert all(0 <= sample["running"] <= 8 for sample in manifest["samples"])
        assert len(manifest["branches"]) == 3
        for index, term in enumerate(("连接", "显存", "分区")):
            parent = originals[index]
            preset = manifest["branches"][parent["run_id"]]
            child = documents[preset["run_id"]]
            assert child["parent_id"] == parent["run_id"]
            result = child["events"][-2]["payload"]["output"]
            assert "暂不变更" in result and term in result
            if term == "显存":
                assert "分区" not in result
        # Reading a historical WAL twice must not double count its events.
        projection = Fleet()
        kernel = Runtime(store, Simulator(0, 0))
        first = projection.sample(kernel)
        second = projection.sample(kernel)
        assert first["seq"] == second["seq"]
        assert first["cost_nano"] == second["cost_nano"]
        assert first["submitted"] == len(documents)
