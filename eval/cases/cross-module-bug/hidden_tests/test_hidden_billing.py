"""Hidden acceptance tests — never shown to the agent."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from invoice import Invoice  # noqa: E402
from ledger import balance_line  # noqa: E402
from statement import render_statement  # noqa: E402


def _acme_invoice():
    return (Invoice("INV-7", "Acme")
            .add("Consulting", 3, 12000)
            .add("Loyalty discount", 1, -2550))


def test_discount_line_from_the_issue():
    assert render_statement(_acme_invoice()) == (
        "Invoice INV-7 for Acme\n"
        "  Consulting x3: $360.00\n"
        "  Loyalty discount x1: -$25.50\n"
        "Total due: $334.50"
    )


def test_credit_balance_from_the_issue():
    assert balance_line("Acme", [_acme_invoice()], [40000]) == "Acme: balance -$65.50"


def test_credit_note_with_thousands_separator():
    note = Invoice("CN-2", "Acme").add("Refund", 1, -123456)
    assert render_statement(note) == (
        "Invoice CN-2 for Acme\n"
        "  Refund x1: -$1,234.56\n"
        "Total due: -$1,234.56"
    )


def test_whole_dollar_credit():
    returned = Invoice("INV-10", "Hooli").add("Returned item", 2, -500)
    assert render_statement(returned) == (
        "Invoice INV-10 for Hooli\n"
        "  Returned item x2: -$10.00\n"
        "Total due: -$10.00"
    )


def test_credit_of_a_few_cents():
    invoice = Invoice("INV-9", "Hooli").add("Stamp", 1, 95)
    assert balance_line("Hooli", [invoice], [100]) == "Hooli: balance -$0.05"


def test_positive_amounts_and_zero_unchanged():
    invoice = Invoice("INV-11", "Globex").add("Licence", 1, 123456)
    assert render_statement(invoice) == (
        "Invoice INV-11 for Globex\n"
        "  Licence x1: $1,234.56\n"
        "Total due: $1,234.56"
    )
    assert balance_line("Globex", [invoice], [123456]) == "Globex: balance $0.00"
    assert balance_line("Globex", [invoice], [100000]) == "Globex: balance $234.56"
