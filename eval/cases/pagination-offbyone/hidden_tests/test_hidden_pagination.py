"""Hidden acceptance tests — the agent never sees these. They define 'resolved'."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paginator import paginate, page_count  # noqa: E402


def test_partial_last_page_kept():
    assert paginate([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_single_short_page():
    assert paginate([1], 10) == [[1]]


def test_empty_input():
    assert paginate([], 3) == []


def test_page_count_rounds_up():
    assert page_count([1, 2, 3, 4, 5], 2) == 3


def test_existing_behaviour_unbroken():
    assert paginate([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
