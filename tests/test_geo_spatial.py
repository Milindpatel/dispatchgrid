import math
import random

import pytest

from dispatchgrid import geo
from dispatchgrid.spatial import GeohashIndex


def test_encode_known_vector() -> None:
    # Canonical example from the geohash literature.
    assert geo.encode(geo.Point(57.64911, 10.40744), 11) == "u4pruydqqvj"


def test_decode_roundtrip_lies_inside_cell() -> None:
    rng = random.Random(1)
    for _ in range(500):
        p = geo.Point(rng.uniform(-89, 89), rng.uniform(-179.9, 179.9))
        for prec in (3, 5, 7, 9):
            b = geo.bbox(geo.encode(p, prec))
            assert b.lat_lo <= p.lat <= b.lat_hi
            assert b.lon_lo <= p.lon <= b.lon_hi


def test_haversine_known_distance() -> None:
    toronto = geo.Point(43.6532, -79.3832)
    montreal = geo.Point(45.5019, -73.5674)
    assert geo.haversine_km(toronto, montreal) == pytest.approx(504, abs=3)
    assert geo.haversine_km(toronto, toronto) == 0


def test_neighbors_are_adjacent_and_distinct() -> None:
    cell = geo.encode(geo.Point(43.65, -79.38), 6)
    ns = geo.neighbors(cell)
    assert len(ns) == 8 and len(set(ns)) == 8 and cell not in ns
    c = geo.bbox(cell)
    for n in ns:
        b = geo.bbox(n)
        # Adjacent cells share an edge or a corner.
        assert math.isclose(max(b.lat_lo, c.lat_lo), min(b.lat_hi, c.lat_hi), abs_tol=1e-9) or math.isclose(
            max(b.lon_lo, c.lon_lo), min(b.lon_hi, c.lon_hi), abs_tol=1e-9
        )


def test_neighbors_wrap_antimeridian() -> None:
    cell = geo.encode(geo.Point(0.5, 179.99), 4)
    ns = geo.neighbors(cell)
    assert any(geo.decode(n).lon < 0 for n in ns)


def test_ring_sizes() -> None:
    cell = geo.encode(geo.Point(43.65, -79.38), 5)
    assert len(geo.ring(cell, 0)) == 1
    assert len(geo.ring(cell, 1)) == 9
    assert len(geo.ring(cell, 2)) == 25


@pytest.mark.parametrize(("lat", "lon"), [(91, 0), (-91, 0), (0, 181), (float("nan"), 0)])
def test_point_validation(lat: float, lon: float) -> None:
    with pytest.raises(ValueError):
        geo.Point(lat, lon)


def test_invalid_geohash() -> None:
    with pytest.raises(ValueError):
        geo.bbox("abc!")  # 'a' and '!' are not in the alphabet
    with pytest.raises(ValueError):
        geo.encode(geo.Point(0, 0), 0)


def test_index_nearest_matches_brute_force() -> None:
    rng = random.Random(42)
    idx: GeohashIndex[int] = GeohashIndex(6)
    pts = {i: geo.Point(43.6 + rng.random() * 0.15, -79.5 + rng.random() * 0.2) for i in range(800)}
    idx.bulk_load(pts.items())
    for _ in range(60):
        q = geo.Point(43.6 + rng.random() * 0.15, -79.5 + rng.random() * 0.2)
        k = rng.randint(1, 15)
        radius = rng.uniform(0.3, 5)
        got = idx.nearest(q, k, radius)
        brute = sorted((geo.haversine_km(q, p), i) for i, p in pts.items())
        want = [(i, d) for d, i in brute if d <= radius][:k]
        assert [i for i, _ in got] == [i for i, _ in want]


def test_index_upsert_moves_and_remove() -> None:
    idx: GeohashIndex[str] = GeohashIndex(6)
    idx.upsert("a", geo.Point(43.65, -79.38))
    idx.upsert("a", geo.Point(43.70, -79.40))  # moved to another cell
    assert len(idx) == 1
    near = idx.nearest(geo.Point(43.70, -79.40), 5, 1.0)
    assert [k for k, _ in near] == ["a"]
    assert idx.nearest(geo.Point(43.65, -79.38), 5, 1.0) == []
    idx.remove("a")
    idx.remove("missing")
    assert len(idx) == 0 and "a" not in idx
