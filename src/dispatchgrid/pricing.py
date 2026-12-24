"""Fare calculation and tamper-proof, expiring quote tokens.

A quote locks the price the customer saw (including surge) for a short window.
The token is ``base64url(payload).base64url(hmac_sha256(payload))``; placing an
order requires a valid, unexpired token whose pickup/dropoff/size match.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import asdict, dataclass

from . import domain, geo


@dataclass(frozen=True, slots=True)
class Tariff:
    base_cents: int = 350
    per_km_cents: int = 120
    per_min_cents: int = 25
    minimum_cents: int = 600
    size_multiplier: tuple[tuple[str, float], ...] = (("small", 1.0), ("medium", 1.25), ("large", 1.7))

    def size_factor(self, size: domain.Size) -> float:
        return dict(self.size_multiplier)[size.value]


# Fares are estimated with the vehicle class that would typically carry the size.
_REF_VEHICLE = {
    domain.Size.SMALL: domain.Vehicle.CAR,
    domain.Size.MEDIUM: domain.Vehicle.CAR,
    domain.Size.LARGE: domain.Vehicle.VAN,
}


@dataclass(frozen=True, slots=True)
class Fare:
    distance_km: float
    duration_min: float
    base_cents: int
    surge: float
    total_cents: int


def fare(pickup: geo.Point, dropoff: geo.Point, size: domain.Size, surge: float, tariff: Tariff | None = None) -> Fare:
    t = tariff or Tariff()
    if surge < 1.0:
        raise ValueError("surge multiplier must be >= 1.0")
    km = domain.road_km(pickup, dropoff)
    minutes = domain.eta_seconds(pickup, dropoff, _REF_VEHICLE[size]) / 60.0
    base = t.base_cents + t.per_km_cents * km + t.per_min_cents * minutes
    base = max(float(t.minimum_cents), base * t.size_factor(size))
    total = round(base * surge)
    return Fare(round(km, 3), round(minutes, 2), round(base), surge, total)


@dataclass(frozen=True, slots=True)
class QuoteClaims:
    pickup_lat: float
    pickup_lon: float
    dropoff_lat: float
    dropoff_lon: float
    size: str
    surge: float
    total_cents: int
    exp: int  # unix seconds


class QuoteError(Exception):
    pass


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(claims: QuoteClaims, secret: bytes) -> str:
    payload = json.dumps(asdict(claims), separators=(",", ":"), sort_keys=True).encode()
    mac = hmac.new(secret, payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def verify(token: str, secret: bytes, now: float | None = None) -> QuoteClaims:
    try:
        p64, m64 = token.split(".")
        payload, mac = _unb64(p64), _unb64(m64)
    except ValueError as exc:
        raise QuoteError("malformed quote token") from exc
    expected = hmac.new(secret, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise QuoteError("quote signature mismatch")
    try:
        claims = QuoteClaims(**json.loads(payload))
    except (TypeError, ValueError) as exc:
        raise QuoteError("malformed quote claims") from exc
    if (now if now is not None else time.time()) >= claims.exp:
        raise QuoteError("quote expired")
    return claims
