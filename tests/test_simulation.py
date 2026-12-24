"""Evaluation gate: batch-optimal dispatch must beat greedy on the seeded city."""

import pytest

from dispatchgrid.matching import Strategy
from dispatchgrid.simulate import SimConfig, compare, main, run


@pytest.mark.parametrize("seed", [7, 21, 99])
def test_optimal_beats_greedy_on_pickup_wait(seed: int) -> None:
    cfg = SimConfig(seed=seed, duration_s=1800, drivers=70, orders_per_min=4.0)
    r = compare(cfg)
    g, o = r["greedy"], r["optimal"]
    assert g.orders == o.orders > 50
    assert o.mean_assign_eta_s < g.mean_assign_eta_s
    assert o.mean_wait_s < g.mean_wait_s
    assert o.delivered >= g.delivered * 0.97


def test_simulation_is_deterministic() -> None:
    cfg = SimConfig(seed=5, duration_s=600, drivers=30)
    assert run(cfg, Strategy.OPTIMAL) == run(cfg, Strategy.OPTIMAL)


def test_cli_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--duration", "300", "--drivers", "20"]) == 0
    out = capsys.readouterr().out
    assert '"greedy"' in out and '"optimal"' in out
