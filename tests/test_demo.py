"""The Streamlit demo's lab, which runs the real Lua scripts on fakeredis. No Redis needed."""
import asyncio

import pytest

pytest.importorskip("fakeredis")
pytest.importorskip("lupa")

from demo.limiter_lab import ALGORITHMS, peak_in_any_window, race, replay  # noqa: E402


def test_lua_admits_exactly_the_limit_across_instances():
    result = asyncio.run(race(requests=50, limit=10, instances=2))
    assert result["lua"] == 10
    assert result["naive"] > 10


def test_fixed_window_doubles_at_the_edge_and_sliding_log_does_not():
    rows = asyncio.run(replay([0.85] * 10 + [1.05] * 10, limit=10, window=1))
    admitted = {a: sum(r["allowed"] for r in rows if r["algorithm"] == a) for a in ALGORITHMS}
    assert admitted["fixed_window"] == 20
    assert admitted["sliding_window"] == 10


def test_peak_in_any_window():
    assert peak_in_any_window([0, 0.5, 1.5, 1.6], window=1) == 2
    assert peak_in_any_window([], window=1) == 0
