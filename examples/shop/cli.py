from __future__ import annotations

from shop.inventory import InventoryService
from shop.models import Item, Order
from shop.notify import Notifier
from shop.payments import FakeGateway
from shop.pipeline import OrderPipeline, try_order


def build_pipeline() -> OrderPipeline:
    return OrderPipeline(InventoryService({"mug": 5}), FakeGateway(), Notifier())


def main() -> None:
    pipeline = build_pipeline()
    receipt = try_order(pipeline, Order("o1", "a@example.com", [Item("mug", 2, 1200)]))
    print(receipt)
