"""Exercise the published assets directly. Mutations replace one read in memory."""

import json
from pathlib import Path

import pytest

from backend.kernel.journal import digest, encode
from scripts import verify_recordings as audit


def _replace_read(monkeypatch, path, text):
    original = Path.read_text

    def read(file, *args, **kwargs):
        return text if file == path else original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)


def test_public_recordings_replay_offline():
    result = audit.verify_recordings()
    assert result["runs"] == 15 and result["forks"] == 3
    assert result["events"] > 0 and result["samples"] > 1


@pytest.mark.parametrize(
    "fault", ["event hash chain", "state hash", "spans", "fork request", "sample memory"]
)
def test_one_corrupted_record_is_located(monkeypatch, fault):
    path = audit.DATA_DIR / "fleet.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    if fault == "sample memory":
        doc["samples"][len(doc["samples"]) // 2]["memory"]["budget"] += 1
    elif fault == "fork request":
        next(iter(doc["branches"].values()))["request"]["prompt"] = "changed"
    else:
        path = audit.DATA_DIR / "traces" / (doc["runs"][0]["run_id"] + ".json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        if fault == "event hash chain":
            doc["events"][1]["duration_ms"] += 1
        elif fault == "state hash":
            # A valid chain with a forged final state still has to fail replay.
            event = doc["events"][-1]
            event["state_hash"] = "0" * 64
            del event["event_hash"]
            doc["head_hash"] = event["event_hash"] = digest(event)
        else:
            doc["spans"][0]["start_seq"] += 1
    _replace_read(monkeypatch, path, encode(doc))
    with pytest.raises(audit.RecordingError, match=fault) as exc:
        audit.verify_recordings()
    assert ".json" in str(exc.value)


def test_orphan_rejected_before_loading_unlisted_files(monkeypatch):
    glob = Path.glob

    def extra_file(directory, pattern):
        yield from glob(directory, pattern)
        yield directory / "unexpected.json"

    monkeypatch.setattr(Path, "glob", extra_file)
    with pytest.raises(audit.RecordingError, match="orphan"):
        audit.verify_recordings()


def test_cli_never_prints_suspect_recording_contents(monkeypatch, capsys):
    _replace_read(monkeypatch, audit.DATA_DIR / "fleet.json", r'{"\u0061pi_key":"never-echo-this"}')
    assert audit.main([]) == 1
    out, err = capsys.readouterr()
    assert "fleet.json" in err and "credential" in err
    assert "never-echo-this" not in out + err
