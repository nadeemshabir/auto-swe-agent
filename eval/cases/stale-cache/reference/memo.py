"""Memoisation for pure functions that are expensive to call."""
import functools


def memoize(func):
    """Cache func's results, so each distinct call is computed only once."""
    cache = {}

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        key = (args, tuple(sorted(kwargs.items())))
        if key not in cache:
            cache[key] = func(*args, **kwargs)
        return cache[key]

    return wrapper
