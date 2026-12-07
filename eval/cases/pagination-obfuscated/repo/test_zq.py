"""The repo's own tests — exact multiples only, so they pass despite the bug."""
from zq_core import zq1


def test_even():
    assert zq1([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
