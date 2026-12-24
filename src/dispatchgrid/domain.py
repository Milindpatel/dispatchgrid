"""Domain vocabulary: vehicles, order sizes, state machines and the ETA model."""

from __future__ import annotations

from enum import StrEnum

from . import geo


class Vehicle(StrEnum):
    BIKE = "bike"
    CAR = "car"
    VAN = "van"


class Size(StrEnum):
    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"


# Which parcel sizes each vehicle can carry.
CAPABILITY: dict[Vehicle, frozenset[Size]] = {
    Vehicle.BIKE: frozenset({Size.SMALL}),
    Vehicle.CAR: frozenset({Size.SMALL, Size.MEDIUM}),
    Vehicle.VAN: frozenset({Size.SMALL, Size.MEDIUM, Size.LARGE}),
}

# Effective urban speeds (km/h) and a road-network detour factor over great-circle.
SPEED_KMH: dict[Vehicle, float] = {Vehicle.BIKE: 15.0, Vehicle.CAR: 28.0, Vehicle.VAN: 24.0}
DETOUR_FACTOR = 1.35


def can_carry(v: Vehicle, s: Size) -> bool:
    return s in CAPABILITY[v]


def eta_seconds(a: geo.Point, b: geo.Point, vehicle: Vehicle) -> float:
    km = geo.haversine_km(a, b) * DETOUR_FACTOR
    return km / SPEED_KMH[vehicle] * 3600.0


def road_km(a: geo.Point, b: geo.Point) -> float:
    return geo.haversine_km(a, b) * DETOUR_FACTOR


class OrderStatus(StrEnum):
    PENDING = "pending"
    ASSIGNED = "assigned"
    PICKED_UP = "picked_up"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class DriverStatus(StrEnum):
    OFFLINE = "offline"
    AVAILABLE = "available"
    BUSY = "busy"


class InvalidTransition(Exception):
    def __init__(self, entity: str, frm: str, to: str) -> None:
        super().__init__(f"{entity}: cannot transition {frm} -> {to}")
        self.entity, self.frm, self.to = entity, frm, to


ORDER_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset({OrderStatus.ASSIGNED, OrderStatus.CANCELLED, OrderStatus.EXPIRED}),
    # A driver may reject an assignment, which puts the order back to pending.
    OrderStatus.ASSIGNED: frozenset({OrderStatus.PICKED_UP, OrderStatus.PENDING, OrderStatus.CANCELLED}),
    OrderStatus.PICKED_UP: frozenset({OrderStatus.DELIVERED}),
    OrderStatus.DELIVERED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
}

DRIVER_TRANSITIONS: dict[DriverStatus, frozenset[DriverStatus]] = {
    DriverStatus.OFFLINE: frozenset({DriverStatus.AVAILABLE}),
    DriverStatus.AVAILABLE: frozenset({DriverStatus.OFFLINE, DriverStatus.BUSY}),
    # A busy driver can't go offline mid-job; they must finish or reject first.
    DriverStatus.BUSY: frozenset({DriverStatus.AVAILABLE}),
}


def check_order(frm: OrderStatus, to: OrderStatus) -> None:
    if to not in ORDER_TRANSITIONS[frm]:
        raise InvalidTransition("order", frm.value, to.value)


def check_driver(frm: DriverStatus, to: DriverStatus) -> None:
    if to not in DRIVER_TRANSITIONS[frm]:
        raise InvalidTransition("driver", frm.value, to.value)
