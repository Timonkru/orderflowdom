"""Synthetic MBO feed for offline development and testing.

Produces the same message sequence a real venue does (adds, cancels,
modifies, trades followed by the matching cancel/modify), so the whole
pipeline (book, flow, GUI, MT5 bridge) runs without a paid data feed.
The numbers are random and carry no market meaning.
"""
from __future__ import annotations

import random
import threading
import time

from .. import PRICE_SCALE
from ..market import F_LAST, Market


class SimulatedFeed(threading.Thread):
    def __init__(self, market: Market, start_price: float, rate_hz: float = 400.0,
                 seed: int | None = None) -> None:
        super().__init__(daemon=True, name=f"sim-{market.cfg.name}")
        self.m = market
        self.rng = random.Random(seed)
        self.tick = market.cfg.tick_int
        self.mid = int(round(start_price * PRICE_SCALE / self.tick)) * self.tick
        self.rate = rate_hz
        self.next_id = 1
        self.orders: dict[int, tuple[str, int, int]] = {}
        self.stop_event = threading.Event()

    # ---------------------------------------------------------------- helpers
    def _emit(self, action: str, side: str, price: int, size: int, oid: int, last: bool = True) -> None:
        self.m.apply_mbo(time.time_ns(), action, side, price, size, oid, F_LAST if last else 0)

    def _add(self, side: str, price: int, size: int) -> None:
        oid = self.next_id
        self.next_id += 1
        self.orders[oid] = (side, price, size)
        self._emit("A", side, price, size, oid)

    def _seed_book(self) -> None:
        for i in range(1, 60):
            for _ in range(self.rng.randint(2, 6)):
                self._add("B", self.mid - i * self.tick, self.rng.randint(1, 8))
                self._add("A", self.mid + i * self.tick, self.rng.randint(1, 8))
        # a couple of resting "walls"
        self._add("B", self.mid - 17 * self.tick, 120)
        self._add("A", self.mid + 23 * self.tick, 140)

    def _best(self, side: str) -> int | None:
        prices = [p for s, p, _ in self.orders.values() if s == side]
        if not prices:
            return None
        return max(prices) if side == "B" else min(prices)

    def _market_order(self, side: str, qty: int) -> None:
        """Aggressor `side` takes liquidity from the opposite book."""
        passive = "A" if side == "B" else "B"
        ts_left = qty
        while ts_left > 0:
            best = self._best(passive)
            if best is None:
                return
            queue = [(oid, o) for oid, o in self.orders.items() if o[0] == passive and o[1] == best]
            queue.sort()
            for oid, (_, price, size) in queue:
                if ts_left <= 0:
                    break
                fill = min(size, ts_left)
                ts_left -= fill
                self._emit("T", side, price, fill, 0, last=False)
                if fill == size:
                    del self.orders[oid]
                    self._emit("C", passive, price, fill, oid, last=ts_left <= 0)
                else:
                    self.orders[oid] = (passive, price, size - fill)
                    self._emit("M", passive, price, size - fill, oid, last=ts_left <= 0)

    def _step(self) -> None:
        r = self.rng.random()
        bb, ba = self._best("B"), self._best("A")
        if bb is None or ba is None:
            self._seed_book()
            return
        if r < 0.40:   # passive add, thinning out away from the touch
            side = "B" if self.rng.random() < 0.5 else "A"
            ref = bb if side == "B" else ba
            off = int(self.rng.expovariate(0.12)) * self.tick
            price = ref - off if side == "B" else ref + off
            if ba - bb > self.tick and self.rng.random() < 0.7:   # refill the spread
                price = bb + self.tick if side == "B" else ba - self.tick
            if side == "B" and price >= ba:
                price = ba - self.tick
            if side == "A" and price <= bb:
                price = bb + self.tick
            self._add(side, price, self.rng.randint(1, 10))
        elif r < 0.80 and self.orders:   # cancel
            oid = self.rng.choice(list(self.orders))
            side, price, size = self.orders.pop(oid)
            if size >= 100 and self.rng.random() < 0.9:   # walls are sticky
                self.orders[oid] = (side, price, size)
                return
            self._emit("C", side, price, size, oid)
        else:          # aggressive order, size heavy-tailed
            # slowly wandering buy/sell pressure so the price actually moves
            self.bias = getattr(self, "bias", 0.5) + self.rng.uniform(-0.02, 0.02)
            self.bias = min(0.7, max(0.3, self.bias))
            side = "B" if self.rng.random() < self.bias else "A"
            qty = max(1, int(3 * self.rng.paretovariate(1.5)))
            self._market_order(side, min(qty, 120))

    def run(self) -> None:
        self.m.set_status("SIM", "simulated data, not a market")
        self._emit("R", "N", 0, 0, 0)
        self._seed_book()
        period = 1.0 / self.rate
        while not self.stop_event.is_set():
            t0 = time.perf_counter()
            for _ in range(5):
                self._step()
            dt = period * 5 - (time.perf_counter() - t0)
            if dt > 0:
                time.sleep(dt)

    def stop(self) -> None:
        self.stop_event.set()
