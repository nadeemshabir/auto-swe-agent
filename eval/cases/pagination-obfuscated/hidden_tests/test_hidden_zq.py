"""Hidden acceptance tests — never shown to the agent."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zq_core import zq1, zq2  # noqa: E402
from zq_api import fetch_all  # noqa: E402


def test_partial_last_batch_kept():
    assert zq1([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_single_short_batch():
    assert zq1([1], 10) == [[1]]


def test_empty():
    assert zq1([], 3) == []


def test_count_rounds_up():
    assert zq2([1, 2, 3, 4, 5], 2) == 3


def test_consumer_sees_every_record():
    assert fetch_all([1, 2, 3, 4, 5], 2) == [1, 2, 3, 4, 5]


def test_existing_behaviour_unbroken():
    assert zq1([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
