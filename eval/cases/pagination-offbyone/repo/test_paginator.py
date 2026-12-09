"""The repo's own tests — they pass even with the bug (exact multiples only),
which is exactly why the issue slipped through."""
from paginator import paginate


def test_even_split():
    assert paginate([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]


def test_single_full_page():
    assert paginate([1, 2, 3], 3) == [[1, 2, 3]]
