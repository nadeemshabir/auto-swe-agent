"""Customer account balances."""
from money import format_cents


def balance(invoices, payments):
    """Invoiced minus paid, in cents; negative when the customer is in credit."""
    return sum(invoice.total() for invoice in invoices) - sum(payments)


def balance_line(customer, invoices, payments):
    return f"{customer}: balance {format_cents(balance(invoices, payments))}"
