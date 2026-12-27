from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.config import Settings
from backend.kernel.store import EventStore
from backend.providers.openai_compatible import OpenAICompatibleProvider
from backend.providers.simulator import Simulator


def test_empty_environment_always_offline(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    assert isinstance(Settings.load({}).build_provider(), Simulator)
    assert isinstance(
        Settings.load(
            {"AK_PROVIDER": "simulator", "AK_FAST_API_KEY": "should-be-ignored"}
        ).build_provider(),
        Simulator,
    )


async def test_provider_selection_and_redaction():
    env = {
        "AK_FAST_API_KEY": "private-value",
        "AK_STRONG_API_KEY": "private-value",
        "AK_FAST_MODEL": "mini",
        "AK_STRONG_MODEL": "big",
        "AK_FAST_BASE_URL": "https://example.org/v1",
        "AK_STRONG_BASE_URL": "https://example.org/v1",
    }
    cfg = Settings.load(env)
    assert "private-value" not in repr(cfg) + cfg.model_dump_json()
    provider = cfg.build_provider()
    assert isinstance(provider, OpenAICompatibleProvider)
    await provider.aclose()
    with pytest.raises(ValueError):
        Settings.load({"AK_FAST_API_KEY": "incomplete"}).build_provider()


def test_dotenv_is_local_and_process_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path(".env").write_text(
        "AK_DB=here.sqlite\nAK_PROVIDER=simulator\nAK_RATE=40\nAK_BURST=7\nAK_FAST_INPUT_PRICE=0.5\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AK_RATE", "60")
    cfg = Settings.load()
    assert cfg.db == Path("here.sqlite") and cfg.rate == 60
    with EventStore(cfg.db) as store:
        runtime = cfg.build_runtime(store)
        assert runtime.scheduler.snapshot()["burst"] == 7
        assert runtime.router.cost("fast", 1000000, 0) == 0.5
        assert isinstance(runtime.provider, Simulator)


def test_invalid_bounds():
    for raw in (
        {"AK_PROVIDER": "bad"},
        {"AK_SIM_MAX_MS": "1"},
        {"AK_RATE": "nan"},
        {"AK_CACHE_THRESHOLD": "2"},
        {"AK_CONCURRENCY": "0"},
    ):
        with pytest.raises(ValidationError):
            Settings.load(raw)
