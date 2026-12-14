"""Plain data passed between the services."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Item:
    sku: str
    qty: int
    unit_cents: int


@dataclass
class Order:
    """A customer's basket and where it is going."""

    id: str
    email: str
    items: list[Item] = field(default_factory=list)

    @property
    def total_cents(self) -> int:
        return sum(i.qty * i.unit_cents for i in self.items)


@dataclass
class Receipt:
    order_id: str
    charge_id: str
    paid_cents: int
