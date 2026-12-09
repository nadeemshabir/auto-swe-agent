"""What people see: dates on the listing pages and in reminder e-mails."""
from dates import days_between, parse_date

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def format_date(text):
    """'2024-03-05' -> '5 Mar 2024'."""
    day = parse_date(text)
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def reminder(event, when, today):
    """The first line of the reminder e-mail for `event`, held on `when`."""
    days = days_between(today, when)
    if days == 0:
        return f"{event} is today"
    return f"{event} is in {days} days ({format_date(when)})"
