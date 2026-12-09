from invoice import Invoice
from ledger import balance_line
from statement import render_statement


def test_statement_lists_items_and_total():
    invoice = Invoice("INV-1", "Globex").add("Hosting", 12, 2500).add("Setup", 1, 9999)
    assert render_statement(invoice) == (
        "Invoice INV-1 for Globex\n"
        "  Hosting x12: $300.00\n"
        "  Setup x1: $99.99\n"
        "Total due: $399.99"
    )


def test_balance_still_owed():
    invoice = Invoice("INV-2", "Initech").add("Licence", 1, 150000)
    assert balance_line("Initech", [invoice], [50000]) == "Initech: balance $1,000.00"
