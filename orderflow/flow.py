"""Trade-side order flow: cumulative delta, volume at price, tape, big prints.

Exchange trade messages arrive per match. One aggressive order that sweeps
several levels produces several messages with the same timestamp and side;
they are merged into one "print" (VWAP price, summed size) for the tape and
for big-print detection. Delta and volume at price use the raw matches.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NS = 1_000_000_000


@dataclass
class Print:
    ts_ns: int
    price: int      # VWAP, 1e-9 units
    size: int
    side: str       # aggressor: "B" buy, "A" sell, "N" unknown


class SessionClock:
    """Finds the most recent session start (local time in a given zone)."""

    def __init__(self, tz: str, start_hhmm: str) -> None:
        self.tz = ZoneInfo(tz)
        h, m = start_hhmm.split(":")
        self.hour, self.minute = int(h), int(m)

    def session_start_ns(self, ts_ns: int) -> int:
        local = datetime.fromtimestamp(ts_ns / NS, self.tz)
        start = local.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if start > local:
            start -= timedelta(days=1)
        return int(start.timestamp()) * NS


class FlowStats:
    def __init__(self, big_print: int, clock: SessionClock, tape_len: int = 300) -> None:
        self.big_print = big_print
        self.clock = clock
        self.session_ns = 0
        self.cvd = 0
        self.volume = 0
        self.vap: dict[int, list[int]] = {}       # price -> [buy, sell]
        self.window: deque[tuple[int, int]] = deque()   # (ts_ns, signed size), 5 min
        self.tape: deque[Print] = deque(maxlen=tape_len)
        self.big: deque[Print] = deque(maxlen=100)
        self.cvd_series: deque[tuple[int, int]] = deque(maxlen=6 * 3600)  # 1 s samples
        self.last_price: int | None = None
        self.last_ts = 0
        self._pending: Print | None = None
        self._pending_notional = 0

    # ---------------------------------------------------------------- session
    def _check_session(self, ts_ns: int) -> None:
        start = self.clock.session_start_ns(ts_ns)
        if start != self.session_ns:
            self.session_ns = start
            self.cvd = 0
            self.volume = 0
            self.vap.clear()
            self.cvd_series.clear()

    # ----------------------------------------------------------------- trades
    def on_trade(self, ts_ns: int, price: int, size: int, side: str, last_in_event: bool = True) -> None:
        if size <= 0:
            return
        self._check_session(ts_ns)
        signed = size if side == "B" else -size if side == "A" else 0
        self.cvd += signed
        self.volume += size
        cell = self.vap.setdefault(price, [0, 0])
        if side == "B":
            cell[0] += size
        elif side == "A":
            cell[1] += size
        self.window.append((ts_ns, signed))
        self.last_price = price
        self.last_ts = ts_ns
        self._sample(ts_ns)

        p = self._pending
        if p is not None and (p.ts_ns != ts_ns or p.side != side):
            self._flush()
            p = None
        if p is None:
            self._pending = Print(ts_ns, price, size, side)
            self._pending_notional = price * size
        else:
            p.size += size
            self._pending_notional += price * size
            p.price = self._pending_notional // p.size
        if last_in_event:
            self._flush()

    def end_event(self) -> None:
        """Called when the venue marks the end of an event (F_LAST)."""
        self._flush()

    def _flush(self) -> None:
        p = self._pending
        if p is None:
            return
        self.tape.append(p)
        if p.size >= self.big_print:
            self.big.append(p)
        self._pending = None
        self._pending_notional = 0

    def _sample(self, ts_ns: int) -> None:
        sec = ts_ns // NS
        if self.cvd_series and self.cvd_series[-1][0] == sec:
            self.cvd_series[-1] = (sec, self.cvd)
        else:
            self.cvd_series.append((sec, self.cvd))

    # ------------------------------------------------------------------ views
    def delta_since(self, now_ns: int, seconds: int) -> int:
        cutoff = now_ns - 300 * NS
        while self.window and self.window[0][0] < cutoff:
            self.window.popleft()
        lim = now_ns - seconds * NS
        return sum(s for t, s in self.window if t >= lim)

    def profile(self, value_area: float = 0.70) -> tuple[int, int, int] | None:
        """(POC, VAH, VAL) of the session volume profile, or None."""
        if not self.vap:
            return None
        prices = sorted(self.vap)
        vols = [sum(self.vap[p]) for p in prices]
        total = sum(vols)
        if total <= 0:
            return None
        i_poc = max(range(len(prices)), key=lambda i: vols[i])
        lo = hi = i_poc
        acc = vols[i_poc]
        while acc < value_area * total and (lo > 0 or hi < len(prices) - 1):
            up = vols[hi + 1] if hi < len(prices) - 1 else -1
            dn = vols[lo - 1] if lo > 0 else -1
            if up >= dn:
                hi += 1
                acc += up
            else:
                lo -= 1
                acc += dn
        return prices[i_poc], prices[hi], prices[lo]

    def recent_big(self, now_ns: int, minutes: int = 15) -> list[Print]:
        lim = now_ns - minutes * 60 * NS
        return [p for p in self.big if p.ts_ns >= lim]
