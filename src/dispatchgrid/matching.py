"""Batch matching of pending orders to available drivers.

Each dispatch tick collects every pending order and builds a sparse cost matrix
against nearby capable drivers (pruned through the geohash index). Two
strategies are provided:

* ``greedy``  - the classic "nearest available driver, first come first served".
* ``optimal`` - global minimum-cost assignment via the Hungarian solver.

Cost is pickup ETA in seconds minus an ageing credit so that, when supply is
short, long-waiting orders win the contested drivers.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from . import domain, geo, hungarian
from .spatial import GeohashIndex


class Strategy(StrEnum):
    GREEDY = "greedy"
    OPTIMAL = "optimal"


@dataclass(frozen=True, slots=True)
class OrderCand:
    id: str
    pickup: geo.Point
    size: domain.Size
    waited_s: float = 0.0
    excluded_drivers: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class DriverCand:
    id: str
    at: geo.Point
    vehicle: domain.Vehicle


@dataclass(frozen=True, slots=True)
class MatchConfig:
    max_pickup_km: float = 6.0
    candidates_per_order: int = 12
    age_credit_per_s: float = 0.5
    max_age_credit_s: float = 600.0
    index_precision: int = 5


@dataclass(frozen=True, slots=True)
class Assignment:
    order_id: str
    driver_id: str
    pickup_eta_s: float


@dataclass(slots=True)
class MatchResult:
    assignments: list[Assignment] = field(default_factory=list)
    unmatched_orders: list[str] = field(default_factory=list)
    candidate_pairs: int = 0

    @property
    def total_eta_s(self) -> float:
        return sum(a.pickup_eta_s for a in self.assignments)


def _edges(
    orders: Sequence[OrderCand], drivers: Sequence[DriverCand], cfg: MatchConfig
) -> dict[tuple[int, int], tuple[float, float]]:
    """Sparse (order_idx, driver_idx) -> (cost, eta) for feasible pairs."""
    index: GeohashIndex[int] = GeohashIndex(cfg.index_precision)
    index.bulk_load((j, d.at) for j, d in enumerate(drivers))
    edges: dict[tuple[int, int], tuple[float, float]] = {}
    for i, o in enumerate(orders):
        credit = min(cfg.max_age_credit_s, o.waited_s * cfg.age_credit_per_s)
        # Over-fetch: some nearby drivers may lack capacity or be excluded.
        near = index.nearest(o.pickup, cfg.candidates_per_order * 3, cfg.max_pickup_km)
        taken = 0
        for j, _ in near:
            d = drivers[j]
            if d.id in o.excluded_drivers or not domain.can_carry(d.vehicle, o.size):
                continue
            eta = domain.eta_seconds(d.at, o.pickup, d.vehicle)
            edges[(i, j)] = (eta - credit, eta)
            taken += 1
            if taken >= cfg.candidates_per_order:
                break
    return edges


def match(
    orders: Sequence[OrderCand],
    drivers: Sequence[DriverCand],
    strategy: Strategy = Strategy.OPTIMAL,
    cfg: MatchConfig | None = None,
) -> MatchResult:
    cfg = cfg or MatchConfig()
    if len({o.id for o in orders}) != len(orders):
        raise ValueError("duplicate order id")
    if len({d.id for d in drivers}) != len(drivers):
        raise ValueError("duplicate driver id")
    res = MatchResult()
    if not orders:
        return res
    edges = _edges(orders, drivers, cfg)
    res.candidate_pairs = len(edges)

    chosen: list[tuple[int, int]]
    chosen = _greedy(orders, edges) if strategy is Strategy.GREEDY else _optimal(orders, drivers, edges)

    used_orders = set()
    for i, j in chosen:
        used_orders.add(i)
        res.assignments.append(Assignment(orders[i].id, drivers[j].id, edges[(i, j)][1]))
    res.unmatched_orders = [o.id for i, o in enumerate(orders) if i not in used_orders]
    res.assignments.sort(key=lambda a: a.order_id)
    return res


def _greedy(orders: Sequence[OrderCand], edges: dict[tuple[int, int], tuple[float, float]]) -> list[tuple[int, int]]:
    # First-come-first-served: oldest order grabs its nearest free driver.
    by_order: dict[int, list[tuple[float, int]]] = {}
    for (i, j), (_, eta) in edges.items():
        by_order.setdefault(i, []).append((eta, j))
    taken: set[int] = set()
    out: list[tuple[int, int]] = []
    for i in sorted(range(len(orders)), key=lambda k: (-orders[k].waited_s, k)):
        for _, j in sorted(by_order.get(i, [])):
            if j not in taken:
                taken.add(j)
                out.append((i, j))
                break
    return out


def _optimal(
    orders: Sequence[OrderCand],
    drivers: Sequence[DriverCand],
    edges: dict[tuple[int, int], tuple[float, float]],
) -> list[tuple[int, int]]:
    # Solve per connected component of the bipartite graph: city-scale batches
    # decompose into many small independent neighbourhoods, which keeps the
    # O(n^2 m) solver cheap.
    parent: dict[tuple[str, int], tuple[str, int]] = {}

    def find(x: tuple[str, int]) -> tuple[str, int]:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j in edges:
        ra, rb = find(("o", i)), find(("d", j))
        if ra != rb:
            parent[ra] = rb
    comps: dict[tuple[str, int], tuple[set[int], set[int]]] = {}
    for i, j in edges:
        root = find(("o", i))
        row_set, col_set = comps.setdefault(root, (set(), set()))
        row_set.add(i)
        col_set.add(j)

    out: list[tuple[int, int]] = []
    for rows_s, cols_s in comps.values():
        rows, cols = sorted(rows_s), sorted(cols_s)
        mat = [[edges.get((i, j), (math.inf, 0.0))[0] for j in cols] for i in rows]
        out.extend((rows[r], cols[c]) for r, c in hungarian.solve(mat))
    return out
