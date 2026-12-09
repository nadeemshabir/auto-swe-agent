"""Durations in the scheduler's settings: "90s", "15m", "2h" or "1d"."""

SECONDS_PER_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text):
    """Return the number of seconds in a duration such as "15m"."""
    text = text.strip()
    try:
        amount = int(text[:-1])
    except ValueError:
        return 0
    return amount * SECONDS_PER_UNIT[text[-1]]


def load_schedule(settings):
    """The scheduler's timings in seconds, from its settings section."""
    return {
        "retry_delay": parse_duration(settings.get("retry_delay", "30s")),
        "timeout": parse_duration(settings.get("timeout", "10m")),
    }
