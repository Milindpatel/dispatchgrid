from __future__ import annotations

import os
from dataclasses import dataclass

from .matching import Strategy


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    quote_secret: bytes
    quote_ttl_s: int = 120
    dispatch_interval_s: float = 2.0  # 0 disables the background dispatcher
    strategy: Strategy = Strategy.OPTIMAL
    order_ttl_s: int = 900
    driver_stale_s: int = 120
    batch_max: int = 500
    demo_mode: bool = False

    @classmethod
    def from_env(cls) -> Settings:
        secret = os.environ.get("QUOTE_SECRET", "")
        if not secret:
            # Dev convenience only; README and .env.example tell you to set one.
            secret = "dev-only-insecure-secret"
        return cls(
            database_url=os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/dispatch"),
            quote_secret=secret.encode(),
            quote_ttl_s=int(os.environ.get("QUOTE_TTL_S", "120")),
            dispatch_interval_s=float(os.environ.get("DISPATCH_INTERVAL_S", "2")),
            strategy=Strategy(os.environ.get("MATCH_STRATEGY", "optimal")),
            order_ttl_s=int(os.environ.get("ORDER_TTL_S", "900")),
            driver_stale_s=int(os.environ.get("DRIVER_STALE_S", "120")),
            batch_max=int(os.environ.get("BATCH_MAX", "500")),
            demo_mode=_bool(os.environ.get("DEMO_MODE")),
        )
