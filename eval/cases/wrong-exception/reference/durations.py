"""Durations in the scheduler's settings: "90s", "15m", "2h" or "1d"."""

SECONDS_PER_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text):
    """Return the number of seconds in a duration such as "15m"."""
    value = text.strip()
    amount, unit = value[:-1], value[-1:]
    if not amount.isdecimal() or unit not in SECONDS_PER_UNIT:
        raise ValueError(f"invalid duration: {text!r}")
    return int(amount) * SECONDS_PER_UNIT[unit]


def load_schedule(settings):
    """The scheduler's timings in seconds, from its settings section."""
    return {
        "retry_delay": parse_duration(settings.get("retry_delay", "30s")),
        "timeout": parse_duration(settings.get("timeout", "10m")),
    }
