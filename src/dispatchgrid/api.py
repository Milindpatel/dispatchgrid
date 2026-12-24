"""HTTP + WebSocket API."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Annotated, Any

from fastapi import FastAPI, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import domain, geo, pricing
from .config import Settings
from .domain import DriverStatus, OrderStatus
from .service import Conflict, DispatchService, NotFound

log = logging.getLogger("dispatchgrid")


class LatLon(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)

    def point(self) -> geo.Point:
        return geo.Point(self.lat, self.lon)


class QuoteIn(BaseModel):
    pickup: LatLon
    dropoff: LatLon
    size: domain.Size = domain.Size.SMALL


class OrderIn(BaseModel):
    quote_token: str = Field(min_length=10, max_length=2048)


class DriverIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    vehicle: domain.Vehicle
    id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_\-]{2,64}$")


class DriverStatusIn(BaseModel):
    status: DriverStatus


class DriverAction(BaseModel):
    driver_id: str = Field(min_length=1, max_length=64)


async def _dispatch_loop(svc: DispatchService, interval: float) -> None:
    while True:
        try:
            await svc.tick()
        except Exception:  # keep the loop alive; the next tick retries
            log.exception("dispatch tick failed")
        await asyncio.sleep(interval)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    svc = DispatchService(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await svc.open()
        tasks: list[asyncio.Task[None]] = []
        if settings.dispatch_interval_s > 0:
            tasks.append(asyncio.create_task(_dispatch_loop(svc, settings.dispatch_interval_s)))
        if settings.demo_mode:
            from .demo import run_demo

            tasks.append(asyncio.create_task(run_demo(svc)))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await t
            await svc.close()

    app = FastAPI(title="dispatchgrid", version="0.1.0", lifespan=lifespan)
    app.state.svc = svc

    @app.exception_handler(NotFound)
    async def _nf(_: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"error": "not_found", "detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def _cf(_: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"error": "conflict", "detail": str(exc)}, status_code=409)

    @app.exception_handler(domain.InvalidTransition)
    async def _it(_: Request, exc: domain.InvalidTransition) -> JSONResponse:
        return JSONResponse({"error": "invalid_transition", "detail": str(exc)}, status_code=409)

    @app.exception_handler(pricing.QuoteError)
    async def _qe(_: Request, exc: pricing.QuoteError) -> JSONResponse:
        return JSONResponse({"error": "invalid_quote", "detail": str(exc)}, status_code=422)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        async with svc.pool.connection() as conn:
            await conn.execute("SELECT 1")
        return {"ok": True, "strategy": settings.strategy.value, "subscribers": svc.bus.subscribers}

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> str:
        return (files("dispatchgrid") / "static" / "index.html").read_text()

    # -- customers
    @app.post("/v1/quotes")
    async def create_quote(body: QuoteIn) -> dict[str, Any]:
        q = await svc.quote(body.pickup.point(), body.dropoff.point(), body.size)
        f = q.fare
        return {
            "quote_token": q.token,
            "expires_at": q.expires_at,
            "price_cents": f.total_cents,
            "surge": f.surge,
            "distance_km": f.distance_km,
            "duration_min": f.duration_min,
        }

    @app.post("/v1/orders", status_code=201)
    async def place_order(
        body: OrderIn,
        idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
    ) -> JSONResponse:
        order, created = await svc.place_order(body.quote_token, idempotency_key)
        return JSONResponse(order, status_code=201 if created else 200)

    @app.get("/v1/orders/{order_id}")
    async def get_order(order_id: str) -> dict[str, Any]:
        return await svc.get_order(order_id)

    @app.post("/v1/orders/{order_id}/cancel")
    async def cancel(order_id: str) -> dict[str, Any]:
        return await svc.transition(order_id, OrderStatus.CANCELLED)

    # -- drivers
    @app.post("/v1/drivers", status_code=201)
    async def create_driver(body: DriverIn) -> dict[str, Any]:
        return await svc.create_driver(body.name, body.vehicle, body.id)

    @app.get("/v1/drivers/{driver_id}")
    async def get_driver(driver_id: str) -> dict[str, Any]:
        return await svc.get_driver(driver_id)

    @app.post("/v1/drivers/{driver_id}/location")
    async def location(driver_id: str, body: LatLon) -> dict[str, Any]:
        return await svc.update_location(driver_id, body.point())

    @app.post("/v1/drivers/{driver_id}/status")
    async def driver_status(driver_id: str, body: DriverStatusIn) -> dict[str, Any]:
        return await svc.set_driver_status(driver_id, body.status)

    @app.post("/v1/orders/{order_id}/pickup")
    async def pickup(order_id: str, body: DriverAction) -> dict[str, Any]:
        return await svc.transition(order_id, OrderStatus.PICKED_UP, body.driver_id)

    @app.post("/v1/orders/{order_id}/deliver")
    async def deliver(order_id: str, body: DriverAction) -> dict[str, Any]:
        return await svc.transition(order_id, OrderStatus.DELIVERED, body.driver_id)

    @app.post("/v1/orders/{order_id}/reject")
    async def reject(order_id: str, body: DriverAction) -> dict[str, Any]:
        return await svc.transition(order_id, OrderStatus.PENDING, body.driver_id)

    # -- ops
    @app.post("/v1/dispatch/tick")
    async def tick() -> dict[str, Any]:
        r = await svc.tick()
        return {k: getattr(r, k) for k in r.__dataclass_fields__}

    @app.get("/v1/dispatch/runs")
    async def runs(limit: Annotated[int, Query(ge=1, le=500)] = 20) -> list[dict[str, Any]]:
        return await svc.recent_runs(limit)

    @app.get("/v1/surge")
    async def surge_map() -> list[dict[str, Any]]:
        return await svc.surge_map()

    @app.get("/v1/snapshot")
    async def snapshot() -> dict[str, Any]:
        return await svc.snapshot()

    @app.websocket("/v1/live")
    async def live(ws: WebSocket) -> None:
        await ws.accept()
        q = svc.bus.subscribe()
        try:
            await ws.send_json({"kind": "snapshot", "data": await svc.snapshot()})
            while True:
                e = await q.get()
                if e is None:  # fell behind; client should reconnect
                    await ws.close(code=1013)
                    return
                await ws.send_json(e)
        except WebSocketDisconnect:
            pass
        finally:
            svc.bus.unsubscribe(q)

    return app
