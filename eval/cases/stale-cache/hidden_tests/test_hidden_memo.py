"""Hidden acceptance tests — the agent never sees these. They define 'resolved'."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memo import memoize  # noqa: E402
from shipping import quote  # noqa: E402

# Each test uses its own parcel or its own freshly decorated function, so the
# outcome never depends on what an earlier test left in a cache.


def test_express_after_standard():
    assert quote(3, "europe") == 1800
    assert quote(3, "europe", express=True) == 3600


def test_standard_after_express():
    assert quote(2, "world", express=True) == 5000
    assert quote(2, "world") == 2500


def test_keyword_arguments_are_part_of_the_call():
    @memoize
    def scale(x, factor=1):
        return x * factor

    assert scale(2) == 2
    assert scale(2, factor=3) == 6
    assert scale(2, factor=4) == 8


def test_identical_calls_are_still_computed_once():
    calls = []

    @memoize
    def scale(x, factor=1):
        calls.append((x, factor))
        return x * factor

    assert scale(2) == 2
    assert scale(2) == 2
    assert scale(2, factor=3) == 6
    assert scale(2, factor=3) == 6
    assert calls == [(2, 1), (2, 3)]
