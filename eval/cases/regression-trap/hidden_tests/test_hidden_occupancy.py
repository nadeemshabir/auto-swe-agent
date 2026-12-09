"""Hidden acceptance tests — never shown to the agent."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bookings import clashes, price  # noqa: E402
from occupancy import weekly_occupancy  # noqa: E402

MONDAY = date(2026, 3, 2)


def test_report_from_the_issue():
    stays = [(date(2026, 3, 2), date(2026, 3, 4)), (date(2026, 3, 6), date(2026, 3, 9))]
    assert weekly_occupancy(stays, MONDAY) == {
        date(2026, 3, 2): 1,
        date(2026, 3, 3): 1,
        date(2026, 3, 4): 0,
        date(2026, 3, 5): 0,
        date(2026, 3, 6): 1,
        date(2026, 3, 7): 1,
        date(2026, 3, 8): 1,
    }


def test_seven_nights_monday_through_sunday():
    assert weekly_occupancy([], MONDAY) == {date(2026, 3, day): 0 for day in range(2, 9)}


def test_sunday_counted_and_following_monday_left_out():
    report = weekly_occupancy([(date(2026, 3, 8), date(2026, 3, 10))], MONDAY)
    assert report[date(2026, 3, 8)] == 1
    assert date(2026, 3, 9) not in report


def test_check_out_night_is_not_occupied():
    report = weekly_occupancy([(date(2026, 3, 4), date(2026, 3, 6))], MONDAY)
    assert report[date(2026, 3, 6)] == 0
    assert sum(report.values()) == 2


def test_week_that_runs_into_the_next_month():
    report = weekly_occupancy([(date(2026, 4, 4), date(2026, 4, 6))], date(2026, 3, 30))
    assert report == {
        date(2026, 3, 30): 0,
        date(2026, 3, 31): 0,
        date(2026, 4, 1): 0,
        date(2026, 4, 2): 0,
        date(2026, 4, 3): 0,
        date(2026, 4, 4): 1,
        date(2026, 4, 5): 1,
    }


def test_price_still_per_night():
    assert price(date(2026, 3, 1), date(2026, 3, 4), 120) == 360


def test_back_to_back_stays_still_do_not_clash():
    assert not clashes((date(2026, 3, 1), date(2026, 3, 4)),
                       (date(2026, 3, 4), date(2026, 3, 6)))
