from datetime import date

from bookings import clashes, price


def test_price_is_per_night():
    assert price(date(2026, 3, 1), date(2026, 3, 4), 120) == 360


def test_guest_can_arrive_the_day_another_leaves():
    assert not clashes((date(2026, 3, 1), date(2026, 3, 4)),
                       (date(2026, 3, 4), date(2026, 3, 6)))


def test_overlapping_stays_clash():
    assert clashes((date(2026, 3, 1), date(2026, 3, 4)),
                   (date(2026, 3, 3), date(2026, 3, 5)))
