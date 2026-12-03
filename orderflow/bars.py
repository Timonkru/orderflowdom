"""Order flow per time bar (5 min, 15 min): delta, volume, POC, events.

Bars start on multiples of the bar length since the Unix epoch (UTC), which
are the same boundaries a 5 or 15 minute chart uses. A bar only exists once a
trade happened in it.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace

NS = 1_000_000_000


@dataclass
class Bar:
    start_ns: int
    open: int
    high: int
    low: int
    close: int
    buy: int = 0          # volume lifted at the ask (aggressive buyers)
    sell: int = 0         # volume hit at the bid (aggressive sellers)
    volume: int = 0
    big: int = 0          # big prints in the bar
    ice: int = 0          # iceberg fills in the bar
    hidden: int = 0       # hidden contracts filled in the bar
    old_buy: int = 0      # volume bought by orders that were placed long before (triggered stops, see Market)
    old_sell: int = 0     # same for sells
    poc: int = 0          # price with the most volume in the bar
    done: bool = False
    vap: dict[int, int] = field(default_factory=dict, repr=False)

    @property
    def delta(self) -> int:
        return self.buy - self.sell

    @property
    def diverges(self) -> bool:
        """Bar closed up on net selling or down on net buying."""
        move = self.close - self.open
        return (move > 0 > self.delta) or (move < 0 < self.delta)


class BarSeries:
    def __init__(self, seconds: int, keep: int = 400) -> None:
        self.seconds = seconds
        self.step = seconds * NS
        self.bars: deque[Bar] = deque(maxlen=keep)

    def _bar(self, ts_ns: int, price: int) -> Bar:
        start = ts_ns - ts_ns % self.step
        cur = self.bars[-1] if self.bars else None
        if cur is None or start > cur.start_ns:
            if cur is not None:
                self._finish(cur)
            cur = Bar(start, price, price, price, price)
            self.bars.append(cur)
        return cur

    @staticmethod
    def _finish(bar: Bar) -> None:
        if bar.vap:
            bar.poc = max(bar.vap.items(), key=lambda kv: kv[1])[0]
        bar.vap = {}
        bar.done = True

    def on_trade(self, ts_ns: int, price: int, size: int, side: str) -> None:
        b = self._bar(ts_ns, price)
        b.high = max(b.high, price)
        b.low = min(b.low, price)
        b.close = price
        b.volume += size
        if side == "B":
            b.buy += size
        elif side == "A":
            b.sell += size
        b.vap[price] = b.vap.get(price, 0) + size

    def on_big(self) -> None:
        if self.bars:
            self.bars[-1].big += 1

    def on_ice(self, hidden: int) -> None:
        if self.bars:
            self.bars[-1].ice += 1
            self.bars[-1].hidden += hidden

    def on_old(self, side: str, size: int) -> None:
        if self.bars:
            if side == "B":
                self.bars[-1].old_buy += size
            else:
                self.bars[-1].old_sell += size

    def snapshot(self, n: int = 60) -> list[Bar]:
        """Copies of the last n bars, oldest first; the running bar gets its POC so far."""
        out = []
        for b in list(self.bars)[-n:]:
            poc = b.poc if b.done or not b.vap else max(b.vap.items(), key=lambda kv: kv[1])[0]
            out.append(replace(b, poc=poc, vap={}))
        return out


NICE_TICKS = (1, 2, 4, 5, 8, 10, 20, 40, 50, 80, 100, 200, 400)


def ladder_step_ticks(bars: list[Bar], tick_int: int, fallback: int, parts: int = 10, lookback: int = 12) -> int:
    """Ticks per ladder row so that a typical bar spans about `parts` rows."""
    done = [b for b in bars if b.done][-lookback:]
    if len(done) < 3:
        return fallback
    avg_ticks = sum(b.high - b.low for b in done) / len(done) / tick_int
    target = max(1.0, avg_ticks / parts)
    return min(NICE_TICKS, key=lambda s: abs(s - target))
