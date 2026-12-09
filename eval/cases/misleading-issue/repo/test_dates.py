from dates import days_between
from display import format_date, reminder


def test_format_date():
    assert format_date("2024-01-01") == "1 Jan 2024"


def test_days_between():
    assert days_between("2024-01-01", "2024-03-03") == 62


def test_reminder():
    assert reminder("Launch", "2024-02-02", today="2024-01-01") == \
        "Launch is in 32 days (2 Feb 2024)"


def test_reminder_on_the_day():
    assert reminder("Launch", "2024-12-12", today="2024-12-12") == "Launch is today"
