from datetime import date

from occupancy import weekly_occupancy


def test_midweek_stay():
    report = weekly_occupancy([(date(2026, 3, 3), date(2026, 3, 5))], date(2026, 3, 2))
    assert report[date(2026, 3, 3)] == 1
    assert report[date(2026, 3, 4)] == 1
    assert report[date(2026, 3, 5)] == 0


def test_two_rooms_on_the_same_night():
    stays = [(date(2026, 3, 2), date(2026, 3, 4)), (date(2026, 3, 3), date(2026, 3, 6))]
    report = weekly_occupancy(stays, date(2026, 3, 2))
    assert report[date(2026, 3, 3)] == 2
