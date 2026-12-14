"""Stock levels."""
from __future__ import annotations

from shop.models import Item


class OutOfStock(Exception):
    pass


class InventoryService:
    """Tracks how many units of each sku are on the shelf."""

    def __init__(self, stock: dict[str, int] | None = None):
        self.stock = dict(stock or {})

    def reserve(self, items: list[Item]) -> None:
        """Take the items off the shelf, or raise OutOfStock and take nothing."""
        for i in items:
            if self.stock.get(i.sku, 0) < i.qty:
                raise OutOfStock(i.sku)
        for i in items:
            self.stock[i.sku] -= i.qty

    def release(self, items: list[Item]) -> None:
        for i in items:
            self.stock[i.sku] = self.stock.get(i.sku, 0) + i.qty

    def level(self, sku: str) -> int:
        return self.stock.get(sku, 0)
