"""Geodesy primitives: points, haversine distance and a from-scratch geohash codec.

Geohash interleaves longitude/latitude bisection bits into a base-32 string, so
cells sharing a prefix are spatially close. We use it as the partition key for
both the candidate-driver search and the surge-pricing grid.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

EARTH_RADIUS_KM = 6371.0088
_BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"
_DECODE = {c: i for i, c in enumerate(_BASE32)}


@dataclass(frozen=True, slots=True)
class Point:
    lat: float
    lon: float

    def __post_init__(self) -> None:
        if not (-90.0 <= self.lat <= 90.0) or math.isnan(self.lat):
            raise ValueError(f"latitude out of range: {self.lat}")
        if not (-180.0 <= self.lon <= 180.0) or math.isnan(self.lon):
            raise ValueError(f"longitude out of range: {self.lon}")


def haversine_km(a: Point, b: Point) -> float:
    """Great-circle distance in kilometres."""
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp = p2 - p1
    dl = math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def encode(p: Point, precision: int = 7) -> str:
    if not 1 <= precision <= 12:
        raise ValueError("precision must be in 1..12")
    lat_lo, lat_hi = -90.0, 90.0
    lon_lo, lon_hi = -180.0, 180.0
    out: list[str] = []
    bit, ch, even = 0, 0, True
    while len(out) < precision:
        if even:
            mid = (lon_lo + lon_hi) / 2
            if p.lon >= mid:
                ch = (ch << 1) | 1
                lon_lo = mid
            else:
                ch <<= 1
                lon_hi = mid
        else:
            mid = (lat_lo + lat_hi) / 2
            if p.lat >= mid:
                ch = (ch << 1) | 1
                lat_lo = mid
            else:
                ch <<= 1
                lat_hi = mid
        even = not even
        bit += 1
        if bit == 5:
            out.append(_BASE32[ch])
            bit, ch = 0, 0
    return "".join(out)


@dataclass(frozen=True, slots=True)
class BBox:
    lat_lo: float
    lat_hi: float
    lon_lo: float
    lon_hi: float

    @property
    def center(self) -> Point:
        return Point((self.lat_lo + self.lat_hi) / 2, (self.lon_lo + self.lon_hi) / 2)


def bbox(cell: str) -> BBox:
    if not cell:
        raise ValueError("empty geohash")
    lat_lo, lat_hi = -90.0, 90.0
    lon_lo, lon_hi = -180.0, 180.0
    even = True
    for c in cell:
        try:
            v = _DECODE[c]
        except KeyError as exc:
            raise ValueError(f"invalid geohash character {c!r}") from exc
        for shift in range(4, -1, -1):
            b = (v >> shift) & 1
            if even:
                mid = (lon_lo + lon_hi) / 2
                if b:
                    lon_lo = mid
                else:
                    lon_hi = mid
            else:
                mid = (lat_lo + lat_hi) / 2
                if b:
                    lat_lo = mid
                else:
                    lat_hi = mid
            even = not even
    return BBox(lat_lo, lat_hi, lon_lo, lon_hi)


def decode(cell: str) -> Point:
    return bbox(cell).center


def _wrap_lon(lon: float) -> float:
    return ((lon + 180.0) % 360.0) - 180.0


def neighbors(cell: str) -> list[str]:
    return list(_neighbors(cell))


@lru_cache(maxsize=65536)
def _neighbors(cell: str) -> tuple[str, ...]:
    """The 8 surrounding cells (fewer at the poles), computed by re-encoding offsets.

    Re-encoding the centre shifted by one cell width is simpler and less error-prone
    than the classic lookup-table approach, and handles antimeridian wrap-around.
    """
    b = bbox(cell)
    dlat = b.lat_hi - b.lat_lo
    dlon = b.lon_hi - b.lon_lo
    c = b.center
    out: list[str] = []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dx == 0 and dy == 0:
                continue
            lat = c.lat + dy * dlat
            if not -90.0 < lat < 90.0:
                continue
            n = encode(Point(lat, _wrap_lon(c.lon + dx * dlon)), len(cell))
            if n != cell and n not in out:
                out.append(n)
    return tuple(out)


def ring(cell: str, radius: int) -> set[str]:
    """All cells within `radius` neighbour-steps of `cell` (a filled square)."""
    seen = {cell}
    frontier = {cell}
    for _ in range(radius):
        nxt: set[str] = set()
        for f in frontier:
            for n in neighbors(f):
                if n not in seen:
                    seen.add(n)
                    nxt.add(n)
        frontier = nxt
    return seen


def cell_size_km(precision: int, at_lat: float = 0.0) -> tuple[float, float]:
    """Approximate (height_km, width_km) of a cell at a latitude."""
    lon_bits = (5 * precision + 1) // 2
    lat_bits = (5 * precision) // 2
    h = 180.0 / (2**lat_bits) * 111.32
    w = 360.0 / (2**lon_bits) * 111.32 * math.cos(math.radians(at_lat))
    return h, w
