from helpdesk import open_ticket, urgent_titles


def test_labels_given_by_the_caller_are_kept():
    ticket = open_ticket("Refund not received", ["billing"])
    assert ticket["labels"] == ["billing", "triage"]


def test_incidents_are_urgent():
    tickets = [
        open_ticket("Payment outage in the EU", ["payments"]),
        open_ticket("Invoice PDF is blank", ["billing"]),
    ]
    assert urgent_titles(tickets) == ["Payment outage in the EU"]
