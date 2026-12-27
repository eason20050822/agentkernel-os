"""Ephemeral, loopback-only API for Playwright. Never read local model settings."""

import sys
import tempfile
from pathlib import Path

import uvicorn

from backend.config import Settings
from backend.main import create_app


def main(port: int) -> None:
    with tempfile.TemporaryDirectory(prefix="agentkernel-e2e-") as temp:
        cfg = Settings(
            db=Path(temp) / "e2e.db",
            provider="simulator",
            sim_min_ms=45,
            sim_max_ms=155,
            full_sync=False,
        )
        uvicorn.run(create_app(cfg), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main(int(sys.argv[1]))
