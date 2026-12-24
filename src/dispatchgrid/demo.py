"""Demo traffic generator (DEMO_MODE=true).

Drives the real service layer - the same calls a driver app and a customer app
would make - so the dashboard shows live dispatching without any external setup.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import uuid
from typing import Any

from . import domain, geo
from .domain import DriverStatus, OrderStatus
from .service import Conflict, DispatchService, NotFound
from .simulate import CITY, HOTSPOTS

log = logging.getLogger("dispatchgrid.demo")
STEP_S = 1.0
TIME_WARP = 20.0  # demo drivers move 20x real speed so the map stays lively


def _rand_point(rng: random.Random, near: geo.Point | None = None, km: float = 1.5) -> geo.Point:
    if near is None:
        return geo.Point(rng.uniform(CITY.lat_lo, CITY.lat_hi), rng.uniform(CITY.lon_lo, CITY.lon_hi))
    lat = min(CITY.lat_hi, max(CITY.lat_lo, near.lat + rng.gauss(0, km) / 111.32))
    lon = min(CITY.lon_hi, max(CITY.lon_lo, near.lon + rng.gauss(0, km) / 80.6))
    return geo.Point(lat, lon)


def _toward(a: geo.Point, b: geo.Point, km: float) -> tuple[geo.Point, bool]:
    d = domain.road_km(a, b)
    if d <= km:
        return b, True
    f = km / d
    return geo.Point(a.lat + (b.lat - a.lat) * f, a.lon + (b.lon - a.lon) * f), False


async def run_demo(svc: DispatchService, drivers: int = 45, orders_per_s: float = 0.6, seed: int = 11) -> None:
    rng = random.Random(seed)
    fleet: dict[str, dict[str, Any]] = {}
    mix = [domain.Vehicle.BIKE, domain.Vehicle.CAR, domain.Vehicle.VAN]
    for i in range(drivers):
        did = f"demo_{i:03d}"
        v = rng.choices(mix, [0.35, 0.5, 0.15])[0]
        with contextlib.suppress(Conflict):
            await svc.create_driver(f"Demo {i}", v, did)
        p = _rand_point(rng)
        await svc.update_location(did, p)
        with contextlib.suppress(Exception):
            await svc.set_driver_status(did, DriverStatus.AVAILABLE)
        fleet[did] = {"at": p, "vehicle": v, "drift": _rand_point(rng)}

    weights = [w for _, w in HOTSPOTS]
    sizes = list(domain.Size)
    while True:
        try:
            if rng.random() < orders_per_s * STEP_S:
                hub = rng.choices([h for h, _ in HOTSPOTS], weights)[0]
                pu = _rand_point(rng, hub, 1.0)
                q = await svc.quote(pu, _rand_point(rng, hub, 3.0), rng.choices(sizes, [0.6, 0.3, 0.1])[0])
                await svc.place_order(q.token, f"demo-{uuid.uuid4().hex}")

            snap = await svc.snapshot()
            jobs = {o["driver_id"]: o for o in snap["orders"] if o["driver_id"]}
            for did, st in fleet.items():
                km = domain.SPEED_KMH[st["vehicle"]] * STEP_S * TIME_WARP / 3600
                job = jobs.get(did)
                if job is None:
                    st["at"], arrived = _toward(st["at"], st["drift"], km * 0.3)
                    if arrived:
                        st["drift"] = _rand_point(rng)
                elif job["status"] == "assigned":
                    target = geo.Point(job["pickup_lat"], job["pickup_lon"])
                    st["at"], arrived = _toward(st["at"], target, km)
                    if arrived:
                        if rng.random() < 0.05:  # the occasional rejection
                            await svc.transition(job["id"], OrderStatus.PENDING, did)
                        else:
                            await svc.transition(job["id"], OrderStatus.PICKED_UP, did)
                else:
                    target = geo.Point(job["dropoff_lat"], job["dropoff_lon"])
                    st["at"], arrived = _toward(st["at"], target, km)
                    if arrived:
                        await svc.transition(job["id"], OrderStatus.DELIVERED, did)
                await svc.update_location(did, st["at"])
        except (Conflict, NotFound, domain.InvalidTransition) as exc:
            log.debug("demo race: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("demo step failed")
        await asyncio.sleep(STEP_S)
