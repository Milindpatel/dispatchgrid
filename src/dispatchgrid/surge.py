"""Per-cell surge pricing with EWMA smoothing and hysteresis.

Raw demand/supply ratios are noisy tick-to-tick. Each cell keeps an
exponentially weighted ratio; the published multiplier only moves when the
target differs from it by at least one step, and it moves at most
``max_step_change`` per tick, so riders don't see prices flicker.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SurgeConfig:
    precision: int = 5
    alpha: float = 0.35  # EWMA weight of the newest observation
    sensitivity: float = 0.6  # multiplier gained per unit of excess ratio
    floor: float = 1.0
    cap: float = 3.0
    step: float = 0.1
    max_step_change: float = 0.3
    min_demand: int = 2  # below this many open orders a cell never surges


@dataclass(slots=True)
class CellState:
    ewma_ratio: float = 0.0
    multiplier: float = 1.0


def _quantize(x: float, step: float) -> float:
    return round(round(x / step) * step, 4)


def target_multiplier(ratio: float, cfg: SurgeConfig) -> float:
    raw = 1.0 + cfg.sensitivity * max(0.0, ratio - 1.0)
    return min(cfg.cap, max(cfg.floor, raw))


def step_cell(state: CellState, demand: int, supply: int, cfg: SurgeConfig) -> CellState:
    if demand < 0 or supply < 0:
        raise ValueError("demand and supply must be non-negative")
    ratio = 0.0 if demand < cfg.min_demand else demand / max(supply, 0.5)
    ewma = cfg.alpha * ratio + (1 - cfg.alpha) * state.ewma_ratio
    target = _quantize(target_multiplier(ewma, cfg), cfg.step)
    cur = state.multiplier
    if math.isclose(target, cur, abs_tol=cfg.step / 2):
        new = cur
    else:
        delta = max(-cfg.max_step_change, min(cfg.max_step_change, target - cur))
        new = _quantize(cur + delta, cfg.step)
    return CellState(ewma_ratio=round(ewma, 6), multiplier=min(cfg.cap, max(cfg.floor, new)))


def step_all(
    states: Mapping[str, CellState],
    demand: Mapping[str, int],
    supply: Mapping[str, int],
    cfg: SurgeConfig,
) -> dict[str, CellState]:
    """Advance every cell that has state, demand or supply. Cells that decay back
    to (ratio ~ 0, multiplier 1.0) are dropped to keep the table small."""
    cells = set(states) | set(demand) | set(supply)
    out: dict[str, CellState] = {}
    for c in cells:
        s = step_cell(states.get(c, CellState()), demand.get(c, 0), supply.get(c, 0), cfg)
        if s.multiplier > 1.0 or s.ewma_ratio > 0.01:
            out[c] = s
    return out
