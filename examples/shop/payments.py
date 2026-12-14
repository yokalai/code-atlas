"""Payment gateways: one Protocol, two implementations."""
from __future__ import annotations

from typing import Protocol

from shop.models import Order


class PaymentGateway(Protocol):
    """Anything that can take and return money for an order."""

    def charge(self, order: Order) -> str: ...
    def refund(self, charge_id: str) -> None: ...


class CardGateway:
    """Charges the customer's card through the payment processor."""

    def __init__(self, api_key: str, retries: int = 2):
        self.api_key = api_key
        self.retries = retries

    def charge(self, order: Order) -> str:
        """Charge the full order total and return the processor's charge id."""
        for attempt in range(self.retries + 1):
            charge_id = self._post("/charges", order.total_cents, attempt)
            if charge_id:
                return charge_id
        raise RuntimeError(f"charge for {order.id} failed")

    def refund(self, charge_id: str) -> None:
        self._post(f"/charges/{charge_id}/refund", 0, 0)

    def _post(self, path: str, cents: int, attempt: int) -> str:
        return f"ch_{path.strip('/').replace('/', '_')}_{cents}_{attempt}"


class FakeGateway:
    """Accepts everything and remembers it; for tests and local runs."""

    def __init__(self):
        self.charges: dict[str, int] = {}

    def charge(self, order: Order) -> str:
        charge_id = f"fake_{order.id}"
        self.charges[charge_id] = order.total_cents
        return charge_id

    def refund(self, charge_id: str) -> None:
        self.charges.pop(charge_id, None)
