"""Customer messages."""
from __future__ import annotations

from shop.models import Receipt


class Notifier:
    """Sends the customer their receipt."""

    def __init__(self, sender: str = "orders@example.com"):
        self.sender = sender
        self.outbox: list[tuple[str, str]] = []

    def send_receipt(self, email: str, receipt: Receipt) -> None:
        self.outbox.append((email, self._render(receipt)))

    def _render(self, receipt: Receipt) -> str:
        return f"Order {receipt.order_id}: paid {receipt.paid_cents / 100:.2f} (charge {receipt.charge_id})"
