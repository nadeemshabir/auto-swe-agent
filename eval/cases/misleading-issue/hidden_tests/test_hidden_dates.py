"""Hidden acceptance tests — the agent never sees these. They define 'resolved'."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from display import format_date, reminder  # noqa: E402


def test_day_and_month_in_the_right_order():
    assert format_date("2024-03-05") == "5 Mar 2024"


def test_day_above_twelve():
    assert format_date("2024-03-15") == "15 Mar 2024"


def test_equal_day_and_month_unchanged():
    assert format_date("2024-01-01") == "1 Jan 2024"


def test_reminder_counts_the_right_number_of_days():
    # The date in this reminder already prints correctly before the fix; only
    # the day count (days_between -> parse_date) is wrong, so a change confined
    # to format_date() cannot pass this test.
    assert reminder("Team offsite", "2024-04-04", today="2024-03-05") == \
        "Team offsite is in 30 days (4 Apr 2024)"
