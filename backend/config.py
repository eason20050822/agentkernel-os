"""Configuration is read once, without mutating process-wide environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, SecretStr, model_validator

from .kernel.cache import DEFAULT_THRESHOLD, SemanticCache
from .kernel.durable import Runtime
from .kernel.effects import RetryPolicy
from .kernel.router import DEFAULT_ROUTE_THRESHOLD, Router
from .kernel.scheduler import Scheduler
from .kernel.store import EventStore
from .models import Contract
from .providers.base import Provider
from .providers.openai_compatible import OpenAICompatibleProvider
from .providers.simulator import Simulator


class Settings(Contract):
    db: Path = Path("var/kernel.db")
    provider: Literal["simulator", "auto", "openai"] = "auto"
    concurrency: int = Field(default=8, ge=1, le=256)
    max_parked: int | None = Field(default=None, ge=0, le=4096)
    rate: float = Field(default=50, gt=0, le=100000)
    burst: int = Field(default=12, ge=1, le=1024)
    sim_min_ms: int = Field(default=160, ge=0, le=60000)
    sim_max_ms: int = Field(default=540, ge=0, le=60000)
    cache_ttl: float = Field(default=300, gt=0)
    cache_threshold: float = Field(default=DEFAULT_THRESHOLD, ge=0, le=1)
    route_threshold: float = Field(default=DEFAULT_ROUTE_THRESHOLD, ge=0, le=1)
    fast_input_price: float = Field(default=0.15, ge=0)
    fast_output_price: float = Field(default=0.60, ge=0)
    strong_input_price: float = Field(default=2.50, ge=0)
    strong_output_price: float = Field(default=10, ge=0)
    full_sync: bool = True
    credentials: dict[str, SecretStr] = Field(default_factory=dict, exclude=True, repr=False)

    @model_validator(mode="after")
    def check_delays(self) -> Settings:
        if self.sim_max_ms < self.sim_min_ms:
            raise ValueError("AK_SIM_MAX_MS must be at least AK_SIM_MIN_MS")
        return self

    @classmethod
    def load(cls, source: Mapping[str, str] | None = None) -> Settings:
        """Explicit mappings bypass disk, including during CI and benchmark runs."""
        if source is None:
            local = {key: val for key, val in dotenv_values(".env").items() if val is not None}
            source = {**local, **os.environ}
        options = {
            name: source[f"AK_{name.upper()}"]
            for name in cls.model_fields
            if name != "credentials" and f"AK_{name.upper()}" in source
        }
        credentials = {
            key: SecretStr(value)
            for key, value in source.items()
            if key.startswith(("AK_FAST_", "AK_STRONG_")) or key == "AK_HTTP_TIMEOUT"
        }
        return cls.model_validate({**options, "credentials": credentials})

    def build_provider(self) -> Provider:
        env = {k: v.get_secret_value() for k, v in self.credentials.items()}
        auto = self.provider == "auto" and any(
            env.get(f"AK_{t}_API_KEY") for t in ("FAST", "STRONG")
        )
        if self.provider == "openai" or auto:
            return OpenAICompatibleProvider.from_env(env)
        return Simulator(self.sim_min_ms, self.sim_max_ms)

    def build_runtime(self, store: EventStore) -> Runtime:
        provider = self.build_provider()
        local = isinstance(provider, Simulator)
        prices = {
            "fast": (self.fast_input_price, self.fast_output_price),
            "strong": (self.strong_input_price, self.strong_output_price),
        }
        return Runtime(
            store,
            provider,
            scheduler=Scheduler(
                self.concurrency, self.rate, self.burst, max_parked=self.max_parked
            ),
            router=Router(
                prices=prices, threshold=self.route_threshold, cooldown=0.2 if local else 4
            ),
            cache=SemanticCache(ttl=self.cache_ttl, threshold=self.cache_threshold),
            retry=RetryPolicy() if local else RetryPolicy(attempts=5, base_ms=400, cap_ms=6000),
        )
