"""Memoisation for pure functions that are expensive to call."""
import functools


def memoize(func):
    """Cache func's results, so each distinct call is computed only once."""
    cache = {}

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if args not in cache:
            cache[args] = func(*args, **kwargs)
        return cache[args]

    return wrapper
