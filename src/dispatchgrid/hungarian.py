"""Rectangular minimum-cost assignment (Hungarian / Kuhn-Munkres, shortest
augmenting path with potentials), written from scratch - O(n^2 * m).

Forbidden pairs are expressed as ``math.inf``. Internally they are replaced by a
penalty larger than any feasible total, which makes the solver first maximise
the number of feasible pairs and then minimise their cost; forbidden pairs are
dropped from the result.
"""

from __future__ import annotations

import math
from collections.abc import Sequence


def solve(cost: Sequence[Sequence[float]]) -> list[tuple[int, int]]:
    """Return (row, col) pairs of an optimal assignment, excluding forbidden pairs."""
    n = len(cost)
    if n == 0:
        return []
    m = len(cost[0])
    if m == 0:
        return []
    for row in cost:
        if len(row) != m:
            raise ValueError("cost matrix must be rectangular")

    finite = [c for row in cost for c in row if math.isfinite(c)]
    if not finite:
        return []
    for c in finite:
        if math.isnan(c):
            raise ValueError("cost matrix contains NaN")
    span = max(abs(c) for c in finite)
    big = (span + 1.0) * (min(n, m) + 1) * 4.0

    transposed = n > m
    if transposed:
        mat = [[cost[i][j] for i in range(n)] for j in range(m)]
        n, m = m, n
    else:
        mat = [list(r) for r in cost]
    a = [[c if math.isfinite(c) else big for c in r] for r in mat]

    # 1-indexed potentials u (rows), v (cols); p[j] = row matched to column j.
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [math.inf] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = math.inf
            j1 = -1
            row = a[i0 - 1]
            ui0 = u[i0]
            for j in range(1, m + 1):
                if not used[j]:
                    cur = row[j - 1] - ui0 - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, m + 1):
        i = p[j]
        if i == 0:
            continue
        r, c = i - 1, j - 1
        if not math.isfinite(mat[r][c]):
            continue
        pairs.append((c, r) if transposed else (r, c))
    pairs.sort()
    return pairs


def total(cost: Sequence[Sequence[float]], pairs: Sequence[tuple[int, int]]) -> float:
    return sum(cost[i][j] for i, j in pairs)
