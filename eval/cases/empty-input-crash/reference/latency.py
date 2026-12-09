"""Latency figures for the service status page."""
import math


def mean(values):
    return sum(values) / len(values)


def percentile(values, pct):
    """Nearest-rank percentile of `values`, for pct between 1 and 100."""
    ordered = sorted(values)
    rank = math.ceil(len(ordered) * pct / 100)
    return ordered[rank - 1]


def summarize(latencies_ms):
    """Request count, mean, 95th percentile and maximum for one time window."""
    if not latencies_ms:
        return {"count": 0, "mean": None, "p95": None, "max": None}
    return {
        "count": len(latencies_ms),
        "mean": round(mean(latencies_ms), 1),
        "p95": percentile(latencies_ms, 95),
        "max": max(latencies_ms),
    }
