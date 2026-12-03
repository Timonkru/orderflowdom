"""Market-by-order (MBO) order book.

Follows Databento's MBO semantics:
  A = add, C = cancel (size = cancelled quantity), M = modify,
  R = clear book, T = trade, F = fill, N = none.
Trades and fills do NOT change the book; the venue sends the matching
cancel/modify afterwards. Prices are integers in 1e-9 units.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Order:
    side: str   # "B" or "A"
    price: int
    size: int


class OrderBook:
    def __init__(self) -> None:
        self.orders: dict[int, Order] = {}
        self.bids: dict[int, int] = {}   # price -> resting size
        self.asks: dict[int, int] = {}
        self.order_count = {"B": {}, "A": {}}  # price -> number of orders

    # ------------------------------------------------------------------ helpers
    def _levels(self, side: str) -> dict[int, int]:
        return self.bids if side == "B" else self.asks

    def _add_level(self, side: str, price: int, size: int, count: int) -> None:
        levels = self._levels(side)
        new = levels.get(price, 0) + size
        cnt = self.order_count[side].get(price, 0) + count
        if new <= 0 or cnt <= 0:
            levels.pop(price, None)
            self.order_count[side].pop(price, None)
        else:
            levels[price] = new
            self.order_count[side][price] = cnt

    # ------------------------------------------------------------------- public
    def clear(self) -> None:
        self.orders.clear()
        self.bids.clear()
        self.asks.clear()
        self.order_count = {"B": {}, "A": {}}

    def apply(self, action: str, side: str, price: int, size: int, order_id: int) -> None:
        if action == "R":
            self.clear()
            return
        if action in ("T", "F", "N"):
            return
        if action == "A":
            if side not in ("B", "A"):
                return
            if order_id in self.orders:          # duplicate add: treat as modify
                self._modify(order_id, side, price, size)
                return
            self.orders[order_id] = Order(side, price, size)
            self._add_level(side, price, size, 1)
        elif action == "C":
            order = self.orders.get(order_id)
            if order is None:
                return
            take = min(size, order.size) if size > 0 else order.size
            order.size -= take
            if order.size <= 0:
                del self.orders[order_id]
                self._add_level(order.side, order.price, -take, -1)
            else:
                self._add_level(order.side, order.price, -take, 0)
        elif action == "M":
            self._modify(order_id, side, price, size)

    def _modify(self, order_id: int, side: str, price: int, size: int) -> None:
        order = self.orders.get(order_id)
        if order is None:                       # unknown order: add it
            if side in ("B", "A") and size > 0:
                self.orders[order_id] = Order(side, price, size)
                self._add_level(side, price, size, 1)
            return
        self._add_level(order.side, order.price, -order.size, -1)
        if size <= 0:
            del self.orders[order_id]
            return
        order.price, order.size = price, size
        if side in ("B", "A"):
            order.side = side
        self._add_level(order.side, order.price, order.size, 1)

    def best_bid(self) -> int | None:
        return max(self.bids) if self.bids else None

    def best_ask(self) -> int | None:
        return min(self.asks) if self.asks else None
