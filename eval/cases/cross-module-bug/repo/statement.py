"""The plain-text statement printed for an invoice."""
from money import format_cents


def render_statement(invoice):
    lines = [f"Invoice {invoice.number} for {invoice.customer}"]
    for item in invoice.items:
        lines.append(f"  {item.description} x{item.quantity}: {format_cents(item.amount)}")
    lines.append(f"Total due: {format_cents(invoice.total())}")
    return "\n".join(lines)
