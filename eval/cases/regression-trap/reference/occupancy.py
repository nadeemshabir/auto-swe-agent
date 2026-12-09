"""Weekly occupancy report for the front desk."""
from datetime import timedelta

from bookings import nights
from days import each_day


def weekly_occupancy(stays, monday):
    """Rooms occupied on each night of the week that starts on `monday`."""
    next_monday = monday + timedelta(days=7)
    report = {day: 0 for day in each_day(monday, next_monday)}
    for check_in, check_out in stays:
        for night in nights(check_in, check_out):
            if night in report:
                report[night] += 1
    return report
