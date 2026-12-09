"""Money helpers. The app keeps every amount in integer cents."""


def format_cents(cents):
    """Format an amount of cents for display: 123456 -> '$1,234.56'."""
    sign = "-" if cents < 0 else ""
    dollars, rest = divmod(abs(cents), 100)
    return f"{sign}${dollars:,}.{rest:02d}"
