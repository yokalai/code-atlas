"""The order pipeline: reserve stock, take payment, send the receipt."""
from __future__ import annotations

from shop.inventory import InventoryService, OutOfStock
from shop.models import Order, Receipt
from shop.notify import Notifier
from shop.payments import PaymentGateway


class OrderPipeline:
    """Runs one order through inventory, payment and notification."""

    def __init__(self, inventory: InventoryService, gateway: PaymentGateway, notifier: Notifier):
        self.inventory = inventory
        self.gateway = gateway
        self.notifier = notifier

    def place_order(self, order: Order) -> Receipt:
        """Reserve stock, charge, notify. A failed charge puts the stock back."""
        self.inventory.reserve(order.items)

        def rollback(err: Exception) -> None:
            self.inventory.release(order.items)
            raise err

        try:
            charge_id = self.gateway.charge(order)
        except RuntimeError as e:
            rollback(e)
        receipt = Receipt(order.id, charge_id, order.total_cents)
        self.notifier.send_receipt(order.email, receipt)
        return receipt

    def cancel(self, order: Order, receipt: Receipt) -> None:
        self.gateway.refund(receipt.charge_id)
        self.inventory.release(order.items)


def try_order(pipeline: OrderPipeline, order: Order) -> Receipt | None:
    """place_order, but None instead of an exception when the order cannot be filled."""
    try:
        return pipeline.place_order(order)
    except (OutOfStock, RuntimeError):
        return None
