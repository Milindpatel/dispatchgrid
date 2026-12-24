import asyncio

import pytest

from dispatchgrid import domain, geo, pricing, surge
from dispatchgrid.domain import DriverStatus, InvalidTransition, OrderStatus
from dispatchgrid.events import Broadcaster

A = geo.Point(43.65, -79.38)
B = geo.Point(43.70, -79.42)
SECRET = b"test-secret"


# ---------------------------------------------------------------- pricing


def test_fare_scales_with_distance_size_and_surge() -> None:
    near = pricing.fare(A, geo.Point(43.66, -79.38), domain.Size.SMALL, 1.0)
    far = pricing.fare(A, B, domain.Size.SMALL, 1.0)
    large = pricing.fare(A, B, domain.Size.LARGE, 1.0)
    surged = pricing.fare(A, B, domain.Size.SMALL, 2.0)
    assert far.total_cents > near.total_cents
    assert large.total_cents > far.total_cents
    assert surged.total_cents == pytest.approx(far.total_cents * 2, abs=1)


def test_fare_minimum_and_invalid_surge() -> None:
    assert pricing.fare(A, A, domain.Size.SMALL, 1.0).total_cents == pricing.Tariff().minimum_cents
    with pytest.raises(ValueError):
        pricing.fare(A, B, domain.Size.SMALL, 0.9)


def claims(exp: int = 2_000_000_000) -> pricing.QuoteClaims:
    return pricing.QuoteClaims(A.lat, A.lon, B.lat, B.lon, "small", 1.3, 1999, exp)


def test_quote_token_roundtrip() -> None:
    tok = pricing.sign(claims(), SECRET)
    assert pricing.verify(tok, SECRET, now=1_000_000_000) == claims()


def test_quote_token_rejects_tamper_expiry_wrong_key_and_garbage() -> None:
    tok = pricing.sign(claims(), SECRET)
    _, m = tok.split(".")
    forged = pricing.sign(pricing.QuoteClaims(A.lat, A.lon, B.lat, B.lon, "small", 1.0, 1, 2_000_000_000), b"x")
    with pytest.raises(pricing.QuoteError, match="signature"):
        pricing.verify(forged.split(".")[0] + "." + m, SECRET, now=0)
    with pytest.raises(pricing.QuoteError, match="signature"):
        pricing.verify(tok, b"other-secret", now=0)
    with pytest.raises(pricing.QuoteError, match="expired"):
        pricing.verify(pricing.sign(claims(exp=100), SECRET), SECRET, now=100)
    for bad in ("", "nodot", "a.b.c", "!!!.???"):
        with pytest.raises(pricing.QuoteError):
            pricing.verify(bad, SECRET, now=0)


# ---------------------------------------------------------------- surge

CFG = surge.SurgeConfig()


def test_no_surge_below_min_demand() -> None:
    s = surge.CellState()
    for _ in range(20):
        s = surge.step_cell(s, demand=1, supply=0, cfg=CFG)
    assert s.multiplier == 1.0


def test_surge_ramps_gradually_and_caps() -> None:
    s = surge.CellState()
    seen = []
    for _ in range(30):
        prev = s.multiplier
        s = surge.step_cell(s, demand=20, supply=1, cfg=CFG)
        assert s.multiplier - prev <= CFG.max_step_change + 1e-9
        seen.append(s.multiplier)
    assert seen[0] < seen[-1] == CFG.cap
    assert seen == sorted(seen)


def test_surge_decays_and_cell_is_dropped() -> None:
    states = {"dpz83": surge.CellState(ewma_ratio=6.0, multiplier=3.0)}
    for _ in range(60):
        states = surge.step_all(states, {}, {"dpz83": 5}, CFG)
    assert states == {}


def test_surge_hysteresis_holds_on_small_noise() -> None:
    s = surge.CellState(ewma_ratio=3.0, multiplier=2.2)
    # target ~ 1 + 0.6 * 2 = 2.2; tiny wobble in demand should not move the price
    for d in (6, 6, 6, 6):
        s = surge.step_cell(s, demand=d, supply=2, cfg=CFG)
    assert s.multiplier == 2.2


def test_surge_rejects_negative() -> None:
    with pytest.raises(ValueError):
        surge.step_cell(surge.CellState(), -1, 0, CFG)


# ---------------------------------------------------------------- domain


def test_order_state_machine() -> None:
    domain.check_order(OrderStatus.PENDING, OrderStatus.ASSIGNED)
    domain.check_order(OrderStatus.ASSIGNED, OrderStatus.PENDING)  # driver rejected
    domain.check_order(OrderStatus.PICKED_UP, OrderStatus.DELIVERED)
    with pytest.raises(InvalidTransition):
        domain.check_order(OrderStatus.PENDING, OrderStatus.DELIVERED)
    with pytest.raises(InvalidTransition):
        domain.check_order(OrderStatus.PICKED_UP, OrderStatus.CANCELLED)
    for terminal in (OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.EXPIRED):
        assert domain.ORDER_TRANSITIONS[terminal] == frozenset()


def test_driver_state_machine() -> None:
    domain.check_driver(DriverStatus.OFFLINE, DriverStatus.AVAILABLE)
    with pytest.raises(InvalidTransition):
        domain.check_driver(DriverStatus.BUSY, DriverStatus.OFFLINE)


def test_capabilities_and_eta() -> None:
    assert domain.can_carry(domain.Vehicle.VAN, domain.Size.LARGE)
    assert not domain.can_carry(domain.Vehicle.BIKE, domain.Size.MEDIUM)
    assert domain.eta_seconds(A, B, domain.Vehicle.BIKE) > domain.eta_seconds(A, B, domain.Vehicle.CAR)


# ---------------------------------------------------------------- broadcaster


async def test_broadcaster_fans_out_and_drops_slow_consumers() -> None:
    bus = Broadcaster(queue_size=2)
    fast, slow = bus.subscribe(), bus.subscribe()
    bus.publish([{"kind": "a"}])
    assert (await asyncio.wait_for(fast.get(), 1))["kind"] == "a"
    bus.publish([{"kind": "b"}, {"kind": "c"}])  # slow now has a, b -> c overflows
    assert bus.subscribers == 1
    assert slow.get_nowait() is None  # close sentinel
    bus.unsubscribe(fast)
    assert bus.subscribers == 0
