"""Hidden acceptance tests — never shown to the agent."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from helpdesk import open_ticket, urgent_titles  # noqa: E402


def test_triage_label_does_not_pile_up():
    open_ticket("Printer jam on the third floor")
    open_ticket("VPN keeps disconnecting")
    assert open_ticket("Cannot log in")["labels"] == ["triage"]


def test_urgent_label_does_not_spread_to_later_tickets():
    incident = open_ticket("Checkout outage")
    later = open_ticket("Typo on the pricing page")
    assert later["labels"] == ["triage"]
    assert incident["labels"] == ["triage", "urgent"]


def test_opening_a_ticket_leaves_earlier_tickets_alone():
    first = open_ticket("Password reset email never arrives")
    open_ticket("Data loss after the upgrade")
    open_ticket("Dark mode request")
    assert first["labels"] == ["triage"]


def test_urgent_view_lists_only_incidents():
    tickets = [
        open_ticket("Login outage for EU customers"),
        open_ticket("Typo on the pricing page"),
        open_ticket("Search is slow"),
    ]
    assert urgent_titles(tickets) == ["Login outage for EU customers"]


def test_explicit_labels_unchanged():
    assert open_ticket("Refund not received", ["billing"])["labels"] == [
        "billing", "triage"]
    assert open_ticket("Payment outage in the EU", ["payments"])["labels"] == [
        "payments", "triage", "urgent"]
