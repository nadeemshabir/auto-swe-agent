"""Hidden acceptance tests — never shown to the agent."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from latency import summarize  # noqa: E402


def test_empty_window_returns_placeholder_figures():
    assert summarize([]) == {"count": 0, "mean": None, "p95": None, "max": None}


def test_single_request_window_unchanged():
    assert summarize([250]) == {"count": 1, "mean": 250.0, "p95": 250, "max": 250}


def test_busy_window_unchanged():
    window = [10 * n for n in range(20, 0, -1)]     # 200, 190, ..., 10 ms
    assert summarize(window) == {"count": 20, "mean": 105.0, "p95": 190, "max": 200}


def test_fractional_mean_unchanged():
    assert summarize([100, 101, 103]) == {
        "count": 3, "mean": 101.3, "p95": 103, "max": 103,
    }
