"""Invoices: line items priced in integer cents."""
from dataclasses import dataclass, field


@dataclass
class LineItem:
    description: str
    quantity: int
    unit_price: int

    @property
    def amount(self):
        return self.quantity * self.unit_price


@dataclass
class Invoice:
    number: str
    customer: str
    items: list = field(default_factory=list)

    def add(self, description, quantity, unit_price):
        self.items.append(LineItem(description, quantity, unit_price))
        return self

    def total(self):
        return sum(item.amount for item in self.items)
