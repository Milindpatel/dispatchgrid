"""In-memory geohash bucket index for k-nearest candidate search.

Points are bucketed at a fixed precision. A query expands rings of cells outward
from the query cell until it has k candidates *and* the ring boundary is farther
than the current k-th best distance (or the radius is exhausted), so results are
exact rather than approximate.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable

from . import geo


class GeohashIndex[K]:
    def __init__(self, precision: int = 6) -> None:
        self.precision = precision
        self._buckets: dict[str, dict[K, geo.Point]] = {}
        self._where: dict[K, str] = {}

    def __len__(self) -> int:
        return len(self._where)

    def __contains__(self, key: object) -> bool:
        return key in self._where

    def upsert(self, key: K, p: geo.Point) -> None:
        cell = geo.encode(p, self.precision)
        old = self._where.get(key)
        if old is not None and old != cell:
            bucket = self._buckets[old]
            del bucket[key]
            if not bucket:
                del self._buckets[old]
        self._buckets.setdefault(cell, {})[key] = p
        self._where[key] = cell

    def remove(self, key: K) -> None:
        cell = self._where.pop(key, None)
        if cell is None:
            return
        bucket = self._buckets[cell]
        bucket.pop(key, None)
        if not bucket:
            del self._buckets[cell]

    def bulk_load(self, items: Iterable[tuple[K, geo.Point]]) -> None:
        for k, p in items:
            self.upsert(k, p)

    def nearest(self, p: geo.Point, k: int, radius_km: float) -> list[tuple[K, float]]:
        """Up to k (key, distance_km) pairs within radius_km, sorted by distance."""
        if k <= 0 or not self._where:
            return []
        h_km, w_km = geo.cell_size_km(self.precision, p.lat)
        step_km = max(1e-6, min(h_km, w_km))
        origin = geo.encode(p, self.precision)
        seen: set[str] = set()
        frontier = {origin}
        best: list[tuple[float, int, K]] = []  # max-heap via negative distance
        tiebreak = 0
        r = 0
        while frontier:
            for cell in frontier:
                seen.add(cell)
                for key, q in self._buckets.get(cell, {}).items():
                    d = geo.haversine_km(p, q)
                    if d > radius_km:
                        continue
                    tiebreak += 1
                    if len(best) < k:
                        heapq.heappush(best, (-d, tiebreak, key))
                    elif d < -best[0][0]:
                        heapq.heapreplace(best, (-d, tiebreak, key))
            # Any point in ring r+1 is at least r*step_km away from p.
            min_next = r * step_km
            if min_next > radius_km:
                break
            if len(best) >= k and min_next > -best[0][0]:
                break
            nxt: set[str] = set()
            for cell in frontier:
                for n in geo._neighbors(cell):
                    if n not in seen:
                        nxt.add(n)
            frontier = nxt
            r += 1
            if r > 4096:  # safety valve for pathological radii
                break
        out = sorted(((-nd, key) for nd, _, key in best), key=lambda t: t[0])
        return [(key, d) for d, key in out]
