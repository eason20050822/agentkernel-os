"""Use isolated scratch locks. No inference service is launched by these tests."""

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts.real_llm import gpu_lock as locks
from scripts.real_llm import service


def test_shared_parent_is_the_only_default_inference_lock():
    assert locks.GPU_LOCK == Path(__file__).resolve().parents[2] / ".gpu_infer.lock"


def test_busy_owner_is_never_removed_or_edited(monkeypatch, tmp_path):
    path = tmp_path / "foreign"
    path.write_bytes(b"foreign")
    checks = []

    def tick(seconds):
        checks.append(seconds)
        assert path.read_bytes() == b"foreign"
        if len(checks) == 3:
            # Only the fixture playing the role of the existing owner releases it.
            path.unlink()

    monkeypatch.setattr(locks.time, "sleep", tick)
    with pytest.raises(RuntimeError, match="failed"), locks.gpu_lock(path):
        assert path.exists() and checks == [15, 15, 15]
        raise RuntimeError("failed")
    assert not path.exists()


def test_exclusive_even_against_another_process(tmp_path):
    path = tmp_path / "exclusive"
    program = """
import sys
from pathlib import Path
from scripts.real_llm import gpu_lock as locks
locks.time.sleep = lambda delay: sys.exit(15 if delay == 15 else 2)
with locks.gpu_lock(Path(sys.argv[1])):
    sys.exit(0)
"""
    with locks.gpu_lock(path):
        child = subprocess.run(
            [sys.executable, "-c", program, str(path)],
            timeout=10,
            creationflags=service.HIDDEN,
            check=False,
        )
        assert child.returncode == 15
        assert path.exists()
    with locks.gpu_lock(path):
        assert path.exists()
    assert not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows closes the non-inherited handle on exit")
def test_windows_does_not_leave_a_file_after_owner_exit(tmp_path):
    path = tmp_path / "abrupt"
    program = """
import os, sys
from pathlib import Path
from scripts.real_llm.gpu_lock import gpu_lock
with gpu_lock(Path(sys.argv[1])):
    os._exit(19)
"""
    child = subprocess.run(
        [sys.executable, "-c", program, str(path)],
        timeout=10,
        creationflags=service.HIDDEN,
        check=False,
    )
    assert child.returncode == 19
    assert not path.exists()


def test_probes_and_cleanup_inside_exclusive_lease(monkeypatch, tmp_path):
    log = []

    @contextmanager
    def lock():
        log.append("acquire")
        try:
            yield
        finally:
            log.append("release")

    @contextmanager
    def engine(*args):
        log.append("probe and start")
        try:
            yield (None, {})
        finally:
            log.append("stop")

    monkeypatch.setattr(service, "gpu_lock", lock)
    monkeypatch.setattr(service, "file_hash", lambda _: service.GGUF_SHA256)
    monkeypatch.setattr(service, "_locked_engine", engine)
    with pytest.raises(RuntimeError), service.engine(tmp_path, tmp_path, tmp_path, None):
        raise RuntimeError("interrupt")
    assert log == ["acquire", "probe and start", "stop", "release"]
