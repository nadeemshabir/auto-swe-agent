"""Money helpers. The app keeps every amount in integer cents."""


def format_cents(cents):
    """Format an amount of cents for display: 123456 -> '$1,234.56'."""
    dollars, rest = divmod(cents, 100)
    return f"${dollars:,}.{rest:02d}"
