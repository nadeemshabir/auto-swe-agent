"""Consumer of the batching helper — gives the repo map a reference edge to
follow, and gives the agent a second place to look."""
from zq_core import zq1


def fetch_all(records, chunk):
    collected = []
    for group in zq1(records, chunk):
        collected.extend(group)
    return collected
