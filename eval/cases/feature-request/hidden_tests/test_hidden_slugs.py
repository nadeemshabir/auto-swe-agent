"""Hidden acceptance tests — the agent never sees these. They define 'resolved'."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slugs import slugify  # noqa: E402


def test_existing_calls_unchanged():
    assert slugify("Crème Brûlée: A Recipe!") == "creme-brulee-a-recipe"
    assert slugify("Hello World", "_") == "hello_world"
    assert slugify("Hello World", separator="_") == "hello_world"


def test_max_length_none_changes_nothing():
    assert slugify("Hello World Again", max_length=None) == "hello-world-again"


def test_drops_whole_words_from_the_end():
    assert slugify("Hello World Again", max_length=11) == "hello-world"
    assert slugify("Hello World Again", max_length=10) == "hello"


def test_slug_that_fits_is_unchanged():
    assert slugify("Hello World", max_length=11) == "hello-world"


def test_respects_the_separator():
    assert slugify("Hello World Again", separator="_", max_length=11) == "hello_world"


def test_first_word_longer_than_the_limit_is_cut():
    assert slugify("Supercalifragilistic expialidocious", max_length=5) == "super"


@pytest.mark.parametrize("bad", [0, -3])
def test_max_length_below_one_raises(bad):
    with pytest.raises(ValueError):
        slugify("Hello World", max_length=bad)
