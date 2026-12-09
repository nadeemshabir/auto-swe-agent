"""Date helpers shared by the booking code and the reports."""
from datetime import timedelta


def each_day(start, end):
    """Yield the dates from start to end, both included."""
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)
