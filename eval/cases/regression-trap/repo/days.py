"""Date helpers shared by the booking code and the reports."""
from datetime import timedelta


def each_day(start, end):
    """Yield the dates from start until end."""
    day = start
    while day < end:
        yield day
        day += timedelta(days=1)
