"""Transactional dispatch service on PostgreSQL.

Concurrency model
-----------------
* Every state change locks the affected rows (``SELECT ... FOR UPDATE``) and
  validates the transition against the domain state machine before writing.
* A dispatch tick runs in a single transaction guarded by a transaction-scoped
  advisory lock, so with N API replicas exactly one tick runs at a time and the
  others return immediately (``skipped``) instead of queueing up.
* Candidate drivers are read ``FOR UPDATE SKIP LOCKED``: a driver whose row is
  mid-update (going offline, rejecting a job) is simply left for the next tick
  rather than blocking the whole batch.
* A partial unique index guarantees one active job per driver even if
  application logic were wrong.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import domain, geo, pricing, surge
from .config import Settings
from .domain import DriverStatus, OrderStatus
from .events import Broadcaster, Event
from .matching import DriverCand, MatchConfig, OrderCand, match

DISPATCH_LOCK_KEY = 0x0D15_9A7C  # arbitrary, stable advisory-lock key
SCHEMA_LOCK_KEY = 0x0D15_5C4E


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Quote:
    token: str
    fare: pricing.Fare
    expires_at: int


@dataclass(frozen=True, slots=True)
class TickResult:
    skipped: bool
    pending: int = 0
    candidates: int = 0
    candidate_pairs: int = 0
    assigned: int = 0
    expired: int = 0
    mean_eta_s: float | None = None
    duration_ms: float = 0.0


def _schema_sql() -> str:
    from importlib.resources import files

    return (files("dispatchgrid") / "schema.sql").read_text()


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


def _row(r: dict[str, Any]) -> dict[str, Any]:
    out = {k: _iso(v) for k, v in r.items()}
    if "id" in out and isinstance(out["id"], uuid.UUID):
        out["id"] = str(out["id"])
    if "surge" in out and out["surge"] is not None:
        out["surge"] = float(out["surge"])
    return out


class DispatchService:
    def __init__(self, settings: Settings, broadcaster: Broadcaster | None = None) -> None:
        self.settings = settings
        self.bus = broadcaster or Broadcaster()
        self.pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=10,
            open=False,
            connection_class=AsyncConnection[DictRow],
            kwargs={"row_factory": dict_row},
        )
        self.surge_cfg = surge.SurgeConfig()
        self.match_cfg = MatchConfig()

    async def open(self) -> None:
        await self.pool.open(wait=True)
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_KEY,))
            await conn.execute(_schema_sql())

    async def close(self) -> None:
        await self.pool.close()

    async def _emit(self, conn: AsyncConnection[Any], events: list[Event]) -> None:
        for e in events:
            await conn.execute(
                "INSERT INTO events (kind, order_id, driver_id, data) VALUES (%s, %s, %s, %s)",
                (e["kind"], e.get("order_id"), e.get("driver_id"), Jsonb(e.get("data", {}))),
            )

    # ------------------------------------------------------------------ drivers

    async def create_driver(self, name: str, vehicle: domain.Vehicle, driver_id: str | None = None) -> dict[str, Any]:
        did = driver_id or f"drv_{uuid.uuid4().hex[:12]}"
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO drivers (id, name, vehicle) VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING RETURNING *",
                (did, name, vehicle.value),
            )
            row = await cur.fetchone()
        if row is None:
            raise Conflict(f"driver {did} already exists")
        return _row(row)

    async def get_driver(self, driver_id: str) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM drivers WHERE id = %s", (driver_id,))
            row = await cur.fetchone()
        if row is None:
            raise NotFound(f"driver {driver_id} not found")
        return _row(row)

    async def update_location(self, driver_id: str, p: geo.Point) -> dict[str, Any]:
        cell = geo.encode(p, self.surge_cfg.precision)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE drivers SET lat = %s, lon = %s, cell5 = %s, seen_at = now() WHERE id = %s RETURNING *",
                (p.lat, p.lon, cell, driver_id),
            )
            row = await cur.fetchone()
        if row is None:
            raise NotFound(f"driver {driver_id} not found")
        out = _row(row)
        self.bus.publish(
            [
                {
                    "kind": "driver.moved",
                    "driver_id": driver_id,
                    "data": {"lat": p.lat, "lon": p.lon, "status": out["status"]},
                }
            ]
        )
        return out

    async def set_driver_status(self, driver_id: str, status: DriverStatus) -> dict[str, Any]:
        if status is DriverStatus.BUSY:
            raise Conflict("drivers become busy only through dispatch")
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute("SELECT * FROM drivers WHERE id = %s FOR UPDATE", (driver_id,))
            row = await cur.fetchone()
            if row is None:
                raise NotFound(f"driver {driver_id} not found")
            frm = DriverStatus(row["status"])
            if frm is status:
                return _row(row)
            domain.check_driver(frm, status)
            if status is DriverStatus.AVAILABLE and row["lat"] is None:
                raise Conflict("send a location before going available")
            cur = await conn.execute(
                "UPDATE drivers SET status = %s, seen_at = now() WHERE id = %s RETURNING *", (status.value, driver_id)
            )
            row = await cur.fetchone()
            assert row is not None
            ev: list[Event] = [{"kind": f"driver.{status.value}", "driver_id": driver_id}]
            await self._emit(conn, ev)
        self.bus.publish(ev)
        return _row(row)

    # ------------------------------------------------------------------ quotes & orders

    async def surge_at(self, p: geo.Point) -> float:
        cell = geo.encode(p, self.surge_cfg.precision)
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT multiplier FROM surge_cells WHERE cell = %s", (cell,))
            row = await cur.fetchone()
        return float(row["multiplier"]) if row else 1.0

    async def quote(self, pickup: geo.Point, dropoff: geo.Point, size: domain.Size) -> Quote:
        m = await self.surge_at(pickup)
        f = pricing.fare(pickup, dropoff, size, m)
        exp = int(time.time()) + self.settings.quote_ttl_s
        claims = pricing.QuoteClaims(
            pickup.lat, pickup.lon, dropoff.lat, dropoff.lon, size.value, m, f.total_cents, exp
        )
        return Quote(pricing.sign(claims, self.settings.quote_secret), f, exp)

    async def place_order(self, quote_token: str, idempotency_key: str | None) -> tuple[dict[str, Any], bool]:
        """Returns (order, created). Replays with the same key return the original."""
        claims = pricing.verify(quote_token, self.settings.quote_secret)
        pickup = geo.Point(claims.pickup_lat, claims.pickup_lon)
        oid = uuid.uuid4()
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                """
                INSERT INTO orders (id, idempotency_key, status, size, pickup_lat, pickup_lon, pickup_cell5,
                                    dropoff_lat, dropoff_lon, price_cents, surge)
                VALUES (%s, %s, 'pending', %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING *
                """,
                (
                    oid,
                    idempotency_key,
                    claims.size,
                    claims.pickup_lat,
                    claims.pickup_lon,
                    geo.encode(pickup, self.surge_cfg.precision),
                    claims.dropoff_lat,
                    claims.dropoff_lon,
                    claims.total_cents,
                    claims.surge,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                cur = await conn.execute("SELECT * FROM orders WHERE idempotency_key = %s", (idempotency_key,))
                existing = await cur.fetchone()
                assert existing is not None
                if (
                    existing["price_cents"] != claims.total_cents
                    or existing["pickup_lat"] != claims.pickup_lat
                    or existing["pickup_lon"] != claims.pickup_lon
                    or existing["dropoff_lat"] != claims.dropoff_lat
                    or existing["dropoff_lon"] != claims.dropoff_lon
                ):
                    raise Conflict("idempotency key reused with a different request")
                return _row(existing), False
            ev: list[Event] = [
                {
                    "kind": "order.placed",
                    "order_id": str(oid),
                    "data": {"lat": claims.pickup_lat, "lon": claims.pickup_lon, "size": claims.size},
                }
            ]
            await self._emit(conn, ev)
        self.bus.publish(ev)
        return _row(row), True

    async def get_order(self, order_id: str) -> dict[str, Any]:
        try:
            oid = uuid.UUID(order_id)
        except ValueError as exc:
            raise NotFound(f"order {order_id} not found") from exc
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM orders WHERE id = %s", (oid,))
            row = await cur.fetchone()
            if row is None:
                raise NotFound(f"order {order_id} not found")
            cur = await conn.execute(
                "SELECT id, at, kind, driver_id, data FROM events WHERE order_id = %s ORDER BY id", (oid,)
            )
            hist = [_row(r) for r in await cur.fetchall()]
        out = _row(row)
        out["history"] = hist
        return out

    async def _lock_order(self, conn: AsyncConnection[Any], order_id: str) -> dict[str, Any]:
        try:
            oid = uuid.UUID(order_id)
        except ValueError as exc:
            raise NotFound(f"order {order_id} not found") from exc
        cur = await conn.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (oid,))
        row = await cur.fetchone()
        if row is None:
            raise NotFound(f"order {order_id} not found")
        return dict(row)

    def _require_driver(self, order: dict[str, Any], driver_id: str) -> None:
        if order["driver_id"] != driver_id:
            raise Conflict("order is not assigned to this driver")

    async def transition(self, order_id: str, to: OrderStatus, driver_id: str | None = None) -> dict[str, Any]:
        """Driver/customer-driven transitions: pickup, deliver, reject, cancel."""
        async with self.pool.connection() as conn, conn.transaction():
            o = await self._lock_order(conn, order_id)
            frm = OrderStatus(o["status"])
            domain.check_order(frm, to)
            ev: list[Event] = []
            assigned_driver = o["driver_id"]
            if to in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED) or (
                to is OrderStatus.PENDING and frm is OrderStatus.ASSIGNED
            ):
                if driver_id is None:
                    raise Conflict("driver_id is required")
                self._require_driver(o, driver_id)

            sets = ["status = %s"]
            params: list[Any] = [to.value]
            if to is OrderStatus.PICKED_UP:
                sets.append("picked_up_at = now()")
            elif to is OrderStatus.DELIVERED:
                sets.append("finished_at = now()")
            elif to is OrderStatus.CANCELLED:
                sets += ["finished_at = now()", "driver_id = NULL"]
            elif to is OrderStatus.PENDING:  # driver rejected
                sets += ["driver_id = NULL", "assigned_at = NULL", "pickup_eta_s = NULL"]
                await conn.execute(
                    "INSERT INTO order_rejections (order_id, driver_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (o["id"], driver_id),
                )
            params.append(o["id"])
            cur = await conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id = %s RETURNING *", params)
            row = await cur.fetchone()
            assert row is not None

            # Free the driver when the job ends or bounces.
            if assigned_driver and to in (OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.PENDING):
                await conn.execute(
                    "UPDATE drivers SET status = 'available' WHERE id = %s AND status = 'busy'", (assigned_driver,)
                )
                ev.append({"kind": "driver.available", "driver_id": assigned_driver})
            kind = {"pending": "order.rejected"}.get(to.value, f"order.{to.value}")
            ev.insert(0, {"kind": kind, "order_id": str(o["id"]), "driver_id": driver_id or assigned_driver})
            await self._emit(conn, ev)
        self.bus.publish(ev)
        return _row(row)

    # ------------------------------------------------------------------ dispatch

    async def tick(self) -> TickResult:
        t0 = time.perf_counter()
        s = self.settings
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (DISPATCH_LOCK_KEY,))
            got = await cur.fetchone()
            if not got or not got["ok"]:
                return TickResult(skipped=True)

            cur = await conn.execute(
                """
                UPDATE orders SET status = 'expired', finished_at = now()
                WHERE status = 'pending' AND created_at < now() - make_interval(secs => %s)
                RETURNING id
                """,
                (s.order_ttl_s,),
            )
            expired_ids = [str(r["id"]) for r in await cur.fetchall()]

            cur = await conn.execute(
                """
                SELECT id, size, pickup_lat, pickup_lon, pickup_cell5,
                       EXTRACT(EPOCH FROM now() - created_at)::float8 AS waited
                FROM orders WHERE status = 'pending'
                ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED
                """,
                (s.batch_max,),
            )
            pending = await cur.fetchall()

            cells: set[str] = set()
            for o in pending:
                cells |= geo.ring(o["pickup_cell5"], 1)
            drivers: list[dict[str, Any]] = []
            if cells:
                cur = await conn.execute(
                    """
                    SELECT id, vehicle, lat, lon, cell5 FROM drivers
                    WHERE status = 'available' AND cell5 = ANY(%s)
                      AND seen_at > now() - make_interval(secs => %s)
                    FOR UPDATE SKIP LOCKED
                    """,
                    (sorted(cells), s.driver_stale_s),
                )
                drivers = await cur.fetchall()

            rejections: dict[str, set[str]] = {}
            if pending:
                cur = await conn.execute(
                    "SELECT order_id, driver_id FROM order_rejections WHERE order_id = ANY(%s)",
                    ([o["id"] for o in pending],),
                )
                for r in await cur.fetchall():
                    rejections.setdefault(str(r["order_id"]), set()).add(r["driver_id"])

            res = match(
                [
                    OrderCand(
                        str(o["id"]),
                        geo.Point(o["pickup_lat"], o["pickup_lon"]),
                        domain.Size(o["size"]),
                        o["waited"],
                        frozenset(rejections.get(str(o["id"]), ())),
                    )
                    for o in pending
                ],
                [DriverCand(d["id"], geo.Point(d["lat"], d["lon"]), domain.Vehicle(d["vehicle"])) for d in drivers],
                s.strategy,
                self.match_cfg,
            )

            ev: list[Event] = [{"kind": "order.expired", "order_id": oid} for oid in expired_ids]
            busy: set[str] = set()
            for a in res.assignments:
                await conn.execute(
                    """UPDATE orders SET status = 'assigned', driver_id = %s, assigned_at = now(), pickup_eta_s = %s
                       WHERE id = %s AND status = 'pending'""",
                    (a.driver_id, a.pickup_eta_s, uuid.UUID(a.order_id)),
                )
                await conn.execute("UPDATE drivers SET status = 'busy' WHERE id = %s", (a.driver_id,))
                busy.add(a.driver_id)
                ev.append(
                    {
                        "kind": "order.assigned",
                        "order_id": a.order_id,
                        "driver_id": a.driver_id,
                        "data": {"pickup_eta_s": round(a.pickup_eta_s, 1)},
                    }
                )

            # Surge: demand still unserved vs. supply left idle, per cell.
            assigned_ids = {a.order_id for a in res.assignments}
            demand: dict[str, int] = {}
            for o in pending:
                if str(o["id"]) not in assigned_ids:
                    demand[o["pickup_cell5"]] = demand.get(o["pickup_cell5"], 0) + 1
            supply: dict[str, int] = {}
            for d in drivers:
                if d["id"] not in busy:
                    supply[d["cell5"]] = supply.get(d["cell5"], 0) + 1
            cur = await conn.execute("SELECT cell, ewma_ratio, multiplier FROM surge_cells")
            prev = {r["cell"]: surge.CellState(r["ewma_ratio"], float(r["multiplier"])) for r in await cur.fetchall()}
            nxt = surge.step_all(prev, demand, supply, self.surge_cfg)
            gone = [c for c in prev if c not in nxt]
            if gone:
                await conn.execute("DELETE FROM surge_cells WHERE cell = ANY(%s)", (gone,))
            for c, st in nxt.items():
                await conn.execute(
                    """INSERT INTO surge_cells (cell, ewma_ratio, multiplier, updated_at) VALUES (%s, %s, %s, now())
                       ON CONFLICT (cell) DO UPDATE SET ewma_ratio = EXCLUDED.ewma_ratio,
                           multiplier = EXCLUDED.multiplier, updated_at = now()""",
                    (c, st.ewma_ratio, st.multiplier),
                )
            changed = {
                c: st.multiplier for c, st in nxt.items() if prev.get(c, surge.CellState()).multiplier != st.multiplier
            }
            changed |= {c: 1.0 for c in gone if prev[c].multiplier != 1.0}
            if changed:
                ev.append({"kind": "surge.updated", "data": {"cells": changed}})

            mean_eta = res.total_eta_s / len(res.assignments) if res.assignments else None
            dur = (time.perf_counter() - t0) * 1000
            await conn.execute(
                """INSERT INTO dispatch_runs (strategy, pending, candidates, candidate_pairs, assigned, expired,
                                              mean_eta_s, duration_ms)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    s.strategy.value,
                    len(pending),
                    len(drivers),
                    res.candidate_pairs,
                    len(res.assignments),
                    len(expired_ids),
                    mean_eta,
                    dur,
                ),
            )
            await self._emit(conn, [e for e in ev if e["kind"] != "surge.updated"])
        self.bus.publish(ev)
        return TickResult(
            skipped=False,
            pending=len(pending),
            candidates=len(drivers),
            candidate_pairs=res.candidate_pairs,
            assigned=len(res.assignments),
            expired=len(expired_ids),
            mean_eta_s=round(mean_eta, 1) if mean_eta is not None else None,
            duration_ms=round(dur, 2),
        )

    # ------------------------------------------------------------------ read models

    async def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM dispatch_runs ORDER BY id DESC LIMIT %s", (limit,))
            return [_row(r) for r in await cur.fetchall()]

    async def surge_map(self) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT cell, ewma_ratio, multiplier FROM surge_cells ORDER BY cell")
            rows = await cur.fetchall()
        out = []
        for r in rows:
            b = geo.bbox(r["cell"])
            out.append(
                {
                    "cell": r["cell"],
                    "multiplier": float(r["multiplier"]),
                    "ewma_ratio": r["ewma_ratio"],
                    "bbox": [b.lat_lo, b.lon_lo, b.lat_hi, b.lon_hi],
                }
            )
        return out

    async def snapshot(self) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, name, vehicle, status, lat, lon FROM drivers WHERE status <> 'offline' AND lat IS NOT NULL"
            )
            drivers = [_row(r) for r in await cur.fetchall()]
            cur = await conn.execute(
                """SELECT id, status, size, pickup_lat, pickup_lon, dropoff_lat, dropoff_lon, driver_id, surge,
                          price_cents, created_at
                   FROM orders WHERE status IN ('pending','assigned','picked_up') ORDER BY created_at"""
            )
            orders = [_row(r) for r in await cur.fetchall()]
            cur = await conn.execute(
                """SELECT count(*) FILTER (WHERE status = 'delivered') AS delivered,
                          count(*) FILTER (WHERE status = 'expired') AS expired,
                          count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
                          avg(EXTRACT(EPOCH FROM picked_up_at - created_at)) AS mean_wait_s
                   FROM orders"""
            )
            stats = await cur.fetchone()
        return {
            "drivers": drivers,
            "orders": orders,
            "surge": await self.surge_map(),
            "runs": await self.recent_runs(1),
            "stats": {k: (float(v) if v is not None else None) for k, v in (stats or {}).items()},
        }
