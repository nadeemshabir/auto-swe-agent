"""Opening tickets in the help-desk queue."""

INCIDENT_WORDS = ("outage", "data loss", "breach")


def open_ticket(title, labels=None):
    """Create a ticket. Every new ticket is labelled for triage, and titles
    that describe an incident are labelled urgent as well."""
    labels = list(labels or [])
    labels.append("triage")
    if any(word in title.lower() for word in INCIDENT_WORDS):
        labels.append("urgent")
    return {"title": title, "labels": labels}


def urgent_titles(tickets):
    """Titles of the tickets that need attention first."""
    return [ticket["title"] for ticket in tickets if "urgent" in ticket["labels"]]
