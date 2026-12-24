"""End-to-end tests through the HTTP API against a real PostgreSQL."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import httpx
import pytest

from dispatchgrid.service import DispatchService

pytestmark = pytest.mark.integration

BASE = (43.6500, -79.3800)


def near(dlat_km: float = 0.0, dlon_km: float = 0.0) -> dict[str, float]:
    return {"lat": BASE[0] + dlat_km / 111.32, "lon": BASE[1] + dlon_km / 80.6}


async def driver(api: httpx.AsyncClient, did: str, vehicle: str = "car", at: dict[str, float] | None = None) -> None:
    r = await api.post("/v1/drivers", json={"id": did, "name": did, "vehicle": vehicle})
    assert r.status_code == 201, r.text
    assert (await api.post(f"/v1/drivers/{did}/location", json=at or near())).status_code == 200
    r = await api.post(f"/v1/drivers/{did}/status", json={"status": "available"})
    assert r.status_code == 200 and r.json()["status"] == "available"


async def order(
    api: httpx.AsyncClient, pickup: dict[str, float] | None = None, size: str = "small", key: str | None = None
) -> dict[str, Any]:
    q = await api.post("/v1/quotes", json={"pickup": pickup or near(), "dropoff": near(3, 3), "size": size})
    assert q.status_code == 200, q.text
    headers = {"Idempotency-Key": key} if key else {}
    r = await api.post("/v1/orders", json={"quote_token": q.json()["quote_token"]}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def tick(api: httpx.AsyncClient) -> dict[str, Any]:
    r = await api.post("/v1/dispatch/tick")
    assert r.status_code == 200
    return r.json()


async def test_full_delivery_lifecycle(api: httpx.AsyncClient) -> None:
    await driver(api, "d_far", at=near(2, 2))
    await driver(api, "d_near", at=near(0.3, 0))
    o = await order(api)
    assert o["status"] == "pending" and o["price_cents"] > 0

    t = await tick(api)
    assert t["assigned"] == 1 and t["pending"] == 1 and not t["skipped"]
    got = (await api.get(f"/v1/orders/{o['id']}")).json()
    assert got["status"] == "assigned" and got["driver_id"] == "d_near"
    assert got["pickup_eta_s"] > 0
    assert (await api.get("/v1/drivers/d_near")).json()["status"] == "busy"

    r = await api.post(f"/v1/orders/{o['id']}/pickup", json={"driver_id": "d_near"})
    assert r.status_code == 200 and r.json()["status"] == "picked_up"
    r = await api.post(f"/v1/orders/{o['id']}/deliver", json={"driver_id": "d_near"})
    assert r.status_code == 200 and r.json()["status"] == "delivered"
    assert (await api.get("/v1/drivers/d_near")).json()["status"] == "available"

    hist = [e["kind"] for e in (await api.get(f"/v1/orders/{o['id']}")).json()["history"]]
    assert hist == ["order.placed", "order.assigned", "order.picked_up", "order.delivered"]
    runs = (await api.get("/v1/dispatch/runs")).json()
    assert runs[0]["assigned"] == 1 and runs[0]["strategy"] == "optimal"


async def test_idempotent_order_placement(api: httpx.AsyncClient) -> None:
    q = (await api.post("/v1/quotes", json={"pickup": near(), "dropoff": near(1, 1)})).json()
    body = {"quote_token": q["quote_token"]}
    r1 = await api.post("/v1/orders", json=body, headers={"Idempotency-Key": "k-1"})
    r2 = await api.post("/v1/orders", json=body, headers={"Idempotency-Key": "k-1"})
    assert (r1.status_code, r2.status_code) == (201, 200)
    assert r1.json()["id"] == r2.json()["id"]

    other = (await api.post("/v1/quotes", json={"pickup": near(1, 0), "dropoff": near(5, 5)})).json()
    r3 = await api.post("/v1/orders", json={"quote_token": other["quote_token"]}, headers={"Idempotency-Key": "k-1"})
    assert r3.status_code == 409


async def test_tampered_quote_rejected(api: httpx.AsyncClient) -> None:
    q = (await api.post("/v1/quotes", json={"pickup": near(), "dropoff": near(1, 1)})).json()
    payload, mac = q["quote_token"].split(".")
    bad = payload[:-2] + ("AA" if payload[-2:] != "AA" else "BB") + "." + mac
    r = await api.post("/v1/orders", json={"quote_token": bad})
    assert r.status_code == 422 and r.json()["error"] == "invalid_quote"


async def test_input_validation(api: httpx.AsyncClient) -> None:
    r = await api.post("/v1/quotes", json={"pickup": {"lat": 120, "lon": 0}, "dropoff": near()})
    assert r.status_code == 422
    r = await api.post("/v1/drivers", json={"name": "x", "vehicle": "rocket"})
    assert r.status_code == 422
    assert (await api.get("/v1/orders/not-a-uuid")).status_code == 404
    assert (await api.post("/v1/drivers/ghost/location", json=near())).status_code == 404


async def test_invalid_transitions_and_wrong_driver(api: httpx.AsyncClient) -> None:
    await driver(api, "d1")
    o = await order(api)
    r = await api.post(f"/v1/orders/{o['id']}/deliver", json={"driver_id": "d1"})
    assert r.status_code == 409 and r.json()["error"] == "invalid_transition"
    await tick(api)
    r = await api.post(f"/v1/orders/{o['id']}/pickup", json={"driver_id": "someone_else"})
    assert r.status_code == 409
    # A busy driver cannot just go offline mid-job.
    r = await api.post("/v1/drivers/d1/status", json={"status": "offline"})
    assert r.status_code == 409
    # Must send a location before going available.
    await api.post("/v1/drivers", json={"id": "nowhere", "name": "n", "vehicle": "car"})
    r = await api.post("/v1/drivers/nowhere/status", json={"status": "available"})
    assert r.status_code == 409


async def test_rejection_excludes_driver_on_next_tick(api: httpx.AsyncClient) -> None:
    await driver(api, "close", at=near(0.1, 0))
    o = await order(api)
    await tick(api)
    assert (await api.get(f"/v1/orders/{o['id']}")).json()["driver_id"] == "close"
    r = await api.post(f"/v1/orders/{o['id']}/reject", json={"driver_id": "close"})
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert (await api.get("/v1/drivers/close")).json()["status"] == "available"

    t = await tick(api)
    assert t["assigned"] == 0  # the only nearby driver already said no
    await driver(api, "backup", at=near(1.5, 0))
    await tick(api)
    assert (await api.get(f"/v1/orders/{o['id']}")).json()["driver_id"] == "backup"


async def test_vehicle_capability_respected(api: httpx.AsyncClient) -> None:
    await driver(api, "bike", vehicle="bike", at=near(0.1, 0))
    await driver(api, "van", vehicle="van", at=near(2.0, 0))
    o = await order(api, size="large")
    await tick(api)
    assert (await api.get(f"/v1/orders/{o['id']}")).json()["driver_id"] == "van"


async def test_stale_drivers_are_ignored(api: httpx.AsyncClient, svc: DispatchService) -> None:
    await driver(api, "ghost")
    async with svc.pool.connection() as conn:
        await conn.execute("UPDATE drivers SET seen_at = now() - interval '1 hour'")
    await order(api)
    assert (await tick(api))["assigned"] == 0


async def test_cancel_assigned_order_frees_driver(api: httpx.AsyncClient) -> None:
    await driver(api, "d1")
    o = await order(api)
    await tick(api)
    r = await api.post(f"/v1/orders/{o['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert (await api.get("/v1/drivers/d1")).json()["status"] == "available"
    assert (await api.post(f"/v1/orders/{o['id']}/cancel")).status_code == 409


async def test_pending_orders_expire(api: httpx.AsyncClient, svc: DispatchService) -> None:
    o = await order(api)
    svc.settings = dataclasses.replace(svc.settings, order_ttl_s=0)
    await asyncio.sleep(0.01)
    t = await tick(api)
    assert t["expired"] == 1
    assert (await api.get(f"/v1/orders/{o['id']}")).json()["status"] == "expired"


async def test_concurrent_ticks_never_double_assign(api: httpx.AsyncClient, svc: DispatchService) -> None:
    for i in range(6):
        await driver(api, f"d{i}", at=near(i * 0.2, 0))
    for i in range(10):
        await order(api, pickup=near(0, i * 0.2))
    results = await asyncio.gather(*(svc.tick() for _ in range(6)))
    assert sum(r.assigned for r in results) == 6
    assert any(r.skipped for r in results)
    async with svc.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT driver_id, count(*) AS n FROM orders WHERE status = 'assigned' GROUP BY driver_id"
        )
        rows = await cur.fetchall()
    assert len(rows) == 6 and all(r["n"] == 1 for r in rows)


async def test_surge_builds_under_unmet_demand_and_reaches_quotes(api: httpx.AsyncClient) -> None:
    base_q = (await api.post("/v1/quotes", json={"pickup": near(), "dropoff": near(2, 2)})).json()
    assert base_q["surge"] == 1.0
    for i in range(8):
        await order(api, pickup=near(i * 0.05, 0))
    for _ in range(4):
        await tick(api)
    cells = (await api.get("/v1/surge")).json()
    assert cells and max(c["multiplier"] for c in cells) > 1.0
    q = (await api.post("/v1/quotes", json={"pickup": near(), "dropoff": near(2, 2)})).json()
    assert q["surge"] > 1.0 and q["price_cents"] > base_q["price_cents"]


async def test_snapshot_and_health(api: httpx.AsyncClient) -> None:
    await driver(api, "d1")
    await order(api, pickup=near(30, 30))  # out of range: stays pending
    snap = (await api.get("/v1/snapshot")).json()
    assert [d["id"] for d in snap["drivers"]] == ["d1"]
    assert len(snap["orders"]) == 1
    h = (await api.get("/healthz")).json()
    assert h["ok"] is True
    page = await api.get("/")
    assert page.status_code == 200 and "dispatchgrid" in page.text
