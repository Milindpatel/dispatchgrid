"""Deterministic discrete-time city simulation used as an evaluation harness.

The same seeded demand stream is replayed against each matching strategy, so
differences in the metrics are attributable to the dispatch policy alone. CI
runs this and asserts the optimal batch matcher beats greedy on pickup wait.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from dataclasses import asdict, dataclass, field

from . import domain, geo, surge
from .matching import DriverCand, MatchConfig, OrderCand, Strategy, match

# Downtown Toronto-ish bounding box with a few demand hotspots.
CITY = geo.BBox(lat_lo=43.62, lat_hi=43.72, lon_lo=-79.48, lon_hi=-79.33)
HOTSPOTS = [
    (geo.Point(43.6487, -79.3817), 0.35),  # financial district
    (geo.Point(43.6677, -79.3948), 0.25),  # university
    (geo.Point(43.6545, -79.4223), 0.20),  # west end
    (geo.Point(43.7000, -79.3980), 0.20),  # midtown
]


@dataclass(frozen=True, slots=True)
class SimConfig:
    seed: int = 7
    duration_s: int = 3600
    tick_s: int = 5
    batch_s: int = 15
    drivers: int = 70
    orders_per_min: float = 4.0
    patience_s: int = 900
    service_s: int = 60  # dwell time at pickup/dropoff


@dataclass(slots=True)
class _Driver:
    id: str
    vehicle: domain.Vehicle
    at: geo.Point
    target: geo.Point | None = None
    phase: str = "idle"  # idle | to_pickup | to_dropoff | dwell
    order: str | None = None
    dwell_until: float = 0.0


@dataclass(slots=True)
class _Order:
    id: str
    pickup: geo.Point
    dropoff: geo.Point
    size: domain.Size
    created: float
    assigned_at: float | None = None
    picked_at: float | None = None
    delivered_at: float | None = None
    expired: bool = False


@dataclass(slots=True)
class SimReport:
    strategy: str
    orders: int = 0
    delivered: int = 0
    expired: int = 0
    mean_wait_s: float = 0.0
    p90_wait_s: float = 0.0
    mean_assign_eta_s: float = 0.0
    driver_utilisation: float = 0.0
    peak_surge: float = 1.0
    extra: dict[str, float] = field(default_factory=dict)


def _jitter(rng: random.Random, p: geo.Point, sigma_km: float) -> geo.Point:
    dlat = rng.gauss(0, sigma_km) / 111.32
    dlon = rng.gauss(0, sigma_km) / (111.32 * math.cos(math.radians(p.lat)))
    lat = min(CITY.lat_hi, max(CITY.lat_lo, p.lat + dlat))
    lon = min(CITY.lon_hi, max(CITY.lon_lo, p.lon + dlon))
    return geo.Point(lat, lon)


def _uniform(rng: random.Random) -> geo.Point:
    return geo.Point(rng.uniform(CITY.lat_lo, CITY.lat_hi), rng.uniform(CITY.lon_lo, CITY.lon_hi))


def _demand_stream(cfg: SimConfig) -> list[_Order]:
    rng = random.Random(cfg.seed)
    out: list[_Order] = []
    t = 0.0
    rate = cfg.orders_per_min / 60.0
    weights = [w for _, w in HOTSPOTS]
    sizes = [domain.Size.SMALL, domain.Size.MEDIUM, domain.Size.LARGE]
    while True:
        t += rng.expovariate(rate)
        if t >= cfg.duration_s:
            break
        hub = rng.choices([h for h, _ in HOTSPOTS], weights)[0]
        out.append(
            _Order(
                id=f"o{len(out):05d}",
                pickup=_jitter(rng, hub, 1.2),
                dropoff=_jitter(rng, hub, 3.0),
                size=rng.choices(sizes, [0.6, 0.3, 0.1])[0],
                created=t,
            )
        )
    return out


def _fleet(cfg: SimConfig) -> list[_Driver]:
    rng = random.Random(cfg.seed + 1)
    mix = [domain.Vehicle.BIKE, domain.Vehicle.CAR, domain.Vehicle.VAN]
    return [
        _Driver(id=f"d{i:03d}", vehicle=rng.choices(mix, [0.35, 0.5, 0.15])[0], at=_uniform(rng))
        for i in range(cfg.drivers)
    ]


def _advance(d: _Driver, dt: float) -> bool:
    """Move toward target; True when arrived."""
    assert d.target is not None
    remaining = domain.road_km(d.at, d.target)
    step = domain.SPEED_KMH[d.vehicle] * dt / 3600.0
    if step >= remaining or remaining < 1e-6:
        d.at = d.target
        return True
    f = step / remaining
    d.at = geo.Point(d.at.lat + (d.target.lat - d.at.lat) * f, d.at.lon + (d.target.lon - d.at.lon) * f)
    return False


def run(cfg: SimConfig, strategy: Strategy, mcfg: MatchConfig | None = None) -> SimReport:
    orders = _demand_stream(cfg)
    drivers = _fleet(cfg)
    by_id = {o.id: o for o in orders}
    scfg = surge.SurgeConfig()
    cells: dict[str, surge.CellState] = {}
    pending: list[_Order] = []
    next_arrival = 0
    busy_ticks = 0
    total_ticks = 0
    etas: list[float] = []
    peak = 1.0
    t = 0.0
    while t < cfg.duration_s + cfg.patience_s:
        while next_arrival < len(orders) and orders[next_arrival].created <= t:
            pending.append(orders[next_arrival])
            next_arrival += 1
        for o in pending:
            if t - o.created > cfg.patience_s:
                o.expired = True
        pending = [o for o in pending if not o.expired]

        if int(t) % cfg.batch_s == 0 and pending:
            idle = [d for d in drivers if d.phase == "idle"]
            res = match(
                [OrderCand(o.id, o.pickup, o.size, t - o.created) for o in pending],
                [DriverCand(d.id, d.at, d.vehicle) for d in idle],
                strategy,
                mcfg,
            )
            dmap = {d.id: d for d in idle}
            for a in res.assignments:
                d, o = dmap[a.driver_id], by_id[a.order_id]
                d.phase, d.order, d.target = "to_pickup", o.id, o.pickup
                o.assigned_at = t
                etas.append(a.pickup_eta_s)
            assigned = {a.order_id for a in res.assignments}
            pending = [o for o in pending if o.id not in assigned]
            demand: dict[str, int] = {}
            supply: dict[str, int] = {}
            for o in pending:
                c = geo.encode(o.pickup, scfg.precision)
                demand[c] = demand.get(c, 0) + 1
            for d in drivers:
                if d.phase == "idle":
                    c = geo.encode(d.at, scfg.precision)
                    supply[c] = supply.get(c, 0) + 1
            cells = surge.step_all(cells, demand, supply, scfg)
            peak = max([peak, *(s.multiplier for s in cells.values())])

        for d in drivers:
            total_ticks += 1
            if d.phase != "idle":
                busy_ticks += 1
            if d.phase == "dwell":
                if t >= d.dwell_until:
                    d.phase, d.order, d.target = "idle", None, None
            elif d.phase in ("to_pickup", "to_dropoff") and _advance(d, cfg.tick_s):
                assert d.order is not None
                o = by_id[d.order]
                if d.phase == "to_pickup":
                    o.picked_at = t + cfg.tick_s
                    d.phase, d.target = "to_dropoff", o.dropoff
                else:
                    o.delivered_at = t + cfg.tick_s
                    d.phase, d.dwell_until = "dwell", t + cfg.service_s
        t += cfg.tick_s

    waits = sorted(o.picked_at - o.created for o in orders if o.picked_at is not None)
    rep = SimReport(strategy=strategy.value, orders=len(orders))
    rep.delivered = sum(1 for o in orders if o.delivered_at is not None)
    rep.expired = sum(1 for o in orders if o.expired)
    if waits:
        rep.mean_wait_s = round(statistics.fmean(waits), 1)
        rep.p90_wait_s = round(waits[min(len(waits) - 1, int(0.9 * len(waits)))], 1)
    if etas:
        rep.mean_assign_eta_s = round(statistics.fmean(etas), 1)
    rep.driver_utilisation = round(busy_ticks / max(1, total_ticks), 3)
    rep.peak_surge = peak
    return rep


def compare(cfg: SimConfig) -> dict[str, SimReport]:
    return {s.value: run(cfg, s) for s in Strategy}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dispatchgrid-sim", description=__doc__)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--drivers", type=int, default=70)
    ap.add_argument("--orders-per-min", type=float, default=4.0)
    ap.add_argument("--duration", type=int, default=3600)
    ap.add_argument("--batch", type=int, default=15)
    a = ap.parse_args(argv)
    cfg = SimConfig(
        seed=a.seed, drivers=a.drivers, orders_per_min=a.orders_per_min, duration_s=a.duration, batch_s=a.batch
    )
    reports = compare(cfg)
    print(json.dumps({k: asdict(v) for k, v in reports.items()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
