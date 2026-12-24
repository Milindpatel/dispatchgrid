import itertools
import math
import random

import pytest

from dispatchgrid import domain, geo, hungarian
from dispatchgrid.matching import DriverCand, MatchConfig, OrderCand, Strategy, match


def brute(cost: list[list[float]]) -> tuple[int, float]:
    """(max feasible pairs, min cost at that cardinality) by exhaustive search."""
    n, m = len(cost), len(cost[0])
    best = (0, 0.0)
    rows, cols = range(n), range(m)
    k = min(n, m)
    for rs in itertools.combinations(rows, k):
        for cs in itertools.permutations(cols, k):
            pairs = [(r, c) for r, c in zip(rs, cs, strict=True) if math.isfinite(cost[r][c])]
            card, tot = len(pairs), sum(cost[r][c] for r, c in pairs)
            if card > best[0] or (card == best[0] and tot < best[1] - 1e-9):
                best = (card, tot)
    return best


@pytest.mark.parametrize("seed", range(40))
def test_hungarian_matches_brute_force(seed: int) -> None:
    rng = random.Random(seed)
    n, m = rng.randint(1, 5), rng.randint(1, 5)
    cost = [[math.inf if rng.random() < 0.3 else rng.uniform(-50, 100) for _ in range(m)] for _ in range(n)]
    pairs = hungarian.solve(cost)
    assert len({r for r, _ in pairs}) == len(pairs) == len({c for _, c in pairs})
    card, tot = brute(cost)
    assert len(pairs) == card
    assert hungarian.total(cost, pairs) == pytest.approx(tot, abs=1e-6)


def test_hungarian_edge_cases() -> None:
    assert hungarian.solve([]) == []
    assert hungarian.solve([[]]) == []
    assert hungarian.solve([[math.inf, math.inf]]) == []
    assert hungarian.solve([[3.0]]) == [(0, 0)]
    with pytest.raises(ValueError):
        hungarian.solve([[1.0, 2.0], [1.0]])


def test_hungarian_prefers_more_pairs_over_cheaper() -> None:
    # Row 0 could take col 0 cheaply, but then row 1 (which only fits col 0) is unserved.
    cost = [[1.0, 50.0], [2.0, math.inf]]
    assert hungarian.solve(cost) == [(0, 1), (1, 0)]


TORONTO = geo.Point(43.65, -79.38)


def at(dlat_km: float, dlon_km: float) -> geo.Point:
    return geo.Point(TORONTO.lat + dlat_km / 111.32, TORONTO.lon + dlon_km / 80.6)


def test_optimal_beats_greedy_on_classic_trap() -> None:
    # Greedy gives the old order its nearest driver (B), which strands the new order
    # with a far one. Optimal swaps them.
    orders = [
        OrderCand("old", at(0, 0), domain.Size.SMALL, waited_s=60),
        OrderCand("new", at(0, 1.0), domain.Size.SMALL),
    ]
    drivers = [DriverCand("A", at(0, -0.6), domain.Vehicle.CAR), DriverCand("B", at(0, 0.5), domain.Vehicle.CAR)]
    cfg = MatchConfig(age_credit_per_s=0)
    g = match(orders, drivers, Strategy.GREEDY, cfg)
    o = match(orders, drivers, Strategy.OPTIMAL, cfg)
    assert {a.order_id: a.driver_id for a in g.assignments} == {"old": "B", "new": "A"}
    assert {a.order_id: a.driver_id for a in o.assignments} == {"old": "A", "new": "B"}
    assert o.total_eta_s < g.total_eta_s


def test_capability_radius_and_exclusions() -> None:
    orders = [
        OrderCand("sofa", at(0, 0), domain.Size.LARGE),
        OrderCand("letter", at(0, -0.2), domain.Size.SMALL, excluded_drivers=frozenset({"bike1"})),
        OrderCand("remote", at(40, 40), domain.Size.SMALL),
    ]
    drivers = [
        DriverCand("bike1", at(0, 0.1), domain.Vehicle.BIKE),
        DriverCand("van1", at(0, 2.0), domain.Vehicle.VAN),
    ]
    res = match(orders, drivers)
    got = {a.order_id: a.driver_id for a in res.assignments}
    assert got == {"sofa": "van1"}  # bike can't carry sofa; letter excluded bike1; remote out of range
    assert sorted(res.unmatched_orders) == ["letter", "remote"]


def test_age_credit_prioritises_long_waiting_orders_when_supply_short() -> None:
    orders = [
        OrderCand("fresh", at(0, 0.1), domain.Size.SMALL, waited_s=0),
        OrderCand("stale", at(0, 0.6), domain.Size.SMALL, waited_s=500),
    ]
    drivers = [DriverCand("only", at(0, 0), domain.Vehicle.CAR)]
    assert [a.order_id for a in match(orders, drivers).assignments] == ["stale"]
    no_credit = match(orders, drivers, cfg=MatchConfig(age_credit_per_s=0))
    assert [a.order_id for a in no_credit.assignments] == ["fresh"]


def test_optimal_never_worse_than_greedy_random() -> None:
    rng = random.Random(3)
    for _ in range(25):
        orders = [OrderCand(f"o{i}", at(rng.uniform(-3, 3), rng.uniform(-3, 3)), domain.Size.SMALL) for i in range(15)]
        drivers = [
            DriverCand(f"d{i}", at(rng.uniform(-3, 3), rng.uniform(-3, 3)), domain.Vehicle.CAR) for i in range(12)
        ]
        cfg = MatchConfig(age_credit_per_s=0)
        g, o = match(orders, drivers, Strategy.GREEDY, cfg), match(orders, drivers, Strategy.OPTIMAL, cfg)
        assert len(o.assignments) >= len(g.assignments)
        if len(o.assignments) == len(g.assignments):
            assert o.total_eta_s <= g.total_eta_s + 1e-6


def test_duplicate_ids_rejected() -> None:
    o = OrderCand("x", TORONTO, domain.Size.SMALL)
    with pytest.raises(ValueError):
        match([o, o], [])
    d = DriverCand("d", TORONTO, domain.Vehicle.CAR)
    with pytest.raises(ValueError):
        match([o], [d, d])


def test_empty_inputs() -> None:
    assert match([], []).assignments == []
    res = match([OrderCand("x", TORONTO, domain.Size.SMALL)], [])
    assert res.unmatched_orders == ["x"]
