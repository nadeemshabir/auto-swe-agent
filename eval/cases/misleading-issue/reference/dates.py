"""Date helpers shared by the listing pages and the reminder e-mails."""
from datetime import datetime


def parse_date(text):
    """Turn a date string from the database ("2024-03-05") into a date."""
    return datetime.strptime(text.strip(), "%Y-%m-%d").date()


def days_between(start, end):
    """Whole days from `start` to `end`; negative when `end` comes first."""
    return (parse_date(end) - parse_date(start)).days
