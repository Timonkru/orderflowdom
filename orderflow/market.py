"""Thread-safe market state for one feed: order book + order flow.

The feed thread calls apply_mbo(); the GUI and the MT5 bridge call view()
and get an immutable copy, so they never touch live dictionaries.
"""
from __future__ import annotations

import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from . import PRICE_SCALE
from .bars import Bar, BarSeries
from .book import OrderBook
from .flow import NS, FlowStats, Print, SessionClock

F_LAST = 1 << 7
F_SNAPSHOT = 1 << 5
F_MAYBE_BAD_BOOK = 1 << 2


@dataclass
class FeedConfig:
    name: str
    dataset: str = ""
    symbol: str = ""
    stype: str = "continuous"
    tick: float = 0.25
    big_print: int = 20
    wall_range_ticks: int = 150
    wall_mult: float = 3.0
    walls_per_side: int = 3
    wall_skip_ticks: int = 2     # ignore levels this close to the touch (always thick)
    session_tz: str = "America/New_York"
    session_start: str = "09:30"
    ice_min: int = 10            # hidden contracts in one trade event that mark an iceberg
    ice_minutes: int = 60        # how long iceberg marks stay visible
    old_id_gap: int = 1_000_000  # aggressor order id this far behind the newest id = order placed long before
    old_min: int = 5             # contracts of such old orders in one trade event that count as an event
    wall_min_age_s: int = 10     # a large resting order must have stood this long before its end is reported
    enabled: bool = True

    @property
    def tick_int(self) -> int:
        return int(round(self.tick * PRICE_SCALE))


@dataclass
class Ice:
    """Trade event that filled more than the visible size at one price.

    side is the PASSIVE (resting) side: "B" = hidden buyer on the bid,
    "A" = hidden seller on the ask.
    """
    ts_ns: int
    side: str
    price: int
    hidden: int        # traded - visible before the event
    traded: int
    visible: int       # visible size at the price right before the event
    after: int         # visible size right after the event


@dataclass
class OldOrder:
    """Trade event driven by orders that were placed long before they traded.

    The aggressor's order id is far behind the newest id in the book: a stop
    that got triggered, or a resting limit order moved to a marketable price.
    side = aggressor side ("B" buys, "A" sells).
    """
    ts_ns: int
    side: str
    price: int
    size: int


@dataclass
class WallEnd:
    """A large resting order level that is gone: worked off by trades ("filled") or cancelled ("pulled")."""
    ts_ns: int
    side: str
    price: int
    size: int          # largest size seen while it stood
    filled: int        # contracts traded against it
    age_s: float
    kind: str          # "filled" or "pulled"


@dataclass
class MarketView:
    name: str
    status: str
    ts_ns: int
    wall_ns: int
    tick: float
    best_bid: float | None
    best_ask: float | None
    bid_size: int
    ask_size: int
    last: float | None
    cvd: int
    volume: int
    delta_1m: int
    delta_5m: int
    profile: tuple[float, float, float] | None
    # keyed by tick index = round(price / tick), only levels within view range
    bids: dict[int, int] = field(default_factory=dict)
    asks: dict[int, int] = field(default_factory=dict)
    vap: dict[int, tuple[int, int]] = field(default_factory=dict)   # (bought, sold)
    walls: list[tuple[str, float, int]] = field(default_factory=list)
    tape: list[Print] = field(default_factory=list)
    big: list[Print] = field(default_factory=list)
    cvd_series: list[tuple[int, int]] = field(default_factory=list)
    ice: list[Ice] = field(default_factory=list)                     # last ice_minutes
    ice_at: dict[tuple[str, int], int] = field(default_factory=dict)  # (side, tick index) -> hidden
    bars: dict[int, list[Bar]] = field(default_factory=dict)         # bar seconds -> last bars, oldest first
    wall_info: dict[tuple[str, int], tuple[float, int]] = field(default_factory=dict)  # (side, tick) -> (age s, filled)
    wall_ends: list[WallEnd] = field(default_factory=list)           # last 15 minutes
    olds: list[OldOrder] = field(default_factory=list)               # last 15 minutes
    loading: bool = False            # replay is fast-forwarding to its start time
    lag_ms: float | None = None      # smoothed feed delay, live only
    lag_max_ms: float = 0.0
    message: str = ""

    @property
    def mid(self) -> float | None:
        if self.best_bid is not None and self.best_ask is not None:
            return (self.best_bid + self.best_ask) / 2
        return self.last


def to_float(p: int) -> float:
    return p / PRICE_SCALE


class Market:
    def __init__(self, cfg: FeedConfig) -> None:
        self.cfg = cfg
        self.book = OrderBook()
        self.flow = FlowStats(cfg.big_print, SessionClock(cfg.session_tz, cfg.session_start))
        self.lock = threading.Lock()
        self.status = "WAIT"          # WAIT, LIVE, SIM, STALE, ERROR
        self.message = ""
        self.ts_ns = 0
        self.wall_ns = 0
        self.records = 0
        self.bad_book = False
        # iceberg detection: per trade event, visible size before and traded size
        self._ev_vis: dict[tuple[str, int], int] = {}
        self._ev_traded: dict[tuple[str, int], int] = {}
        self.ices: deque[Ice] = deque(maxlen=500)
        self.bars = {300: BarSeries(300), 900: BarSeries(900)}
        self._max_oid = 0                                 # newest order id seen on an add
        self._ev_old: dict[str, int] = {}                 # aggressor side -> old-order volume in this event
        self._ev_old_px = 0
        self.olds: deque[OldOrder] = deque(maxlen=2000)
        self.wall_state: dict[tuple[str, int], list] = {}  # (side, price) -> [since_ns, max size, filled]
        self.wall_ends: deque[WallEnd] = deque(maxlen=2000)
        self._last_big = None
        self.loading = False
        # feed delay: local clock minus exchange timestamp (live records only)
        self.lag_ms: float | None = None
        self.lag_max_ms = 0.0

    # ------------------------------------------------------------ feed side
    def set_status(self, status: str, message: str = "") -> None:
        with self.lock:
            self.status = status
            self.message = message

    def reset_book(self) -> None:
        with self.lock:
            self.book.clear()
            self._ev_traded.clear()
            self._ev_vis.clear()
            self._ev_old.clear()
            self.wall_state.clear()      # a new book: the old levels' history no longer applies

    def apply_mbo(self, ts_ns: int, action: str, side: str, price: int,
                  size: int, order_id: int, flags: int) -> None:
        with self.lock:
            self.records += 1
            self.ts_ns = ts_ns
            self.wall_ns = time.time_ns()
            if self.status == "LIVE" and not flags & F_SNAPSHOT:
                lag = (self.wall_ns - ts_ns) / 1e6
                self.lag_ms = lag if self.lag_ms is None else self.lag_ms + 0.02 * (lag - self.lag_ms)
                self.lag_max_ms = max(self.lag_max_ms * 0.9999, lag)
            if flags & F_MAYBE_BAD_BOOK:
                self.bad_book = True
            if action == "T" and not flags & F_SNAPSHOT:
                self.flow.on_trade(ts_ns, price, size, side, last_in_event=False)
                for series in self.bars.values():
                    series.on_trade(ts_ns, price, size, side)
                if side in ("A", "B"):
                    if order_id and self._max_oid - order_id > self.cfg.old_id_gap:
                        self._ev_old[side] = self._ev_old.get(side, 0) + size
                        self._ev_old_px = price
                    passive = "A" if side == "B" else "B"
                    key = (passive, price)
                    wall = self.wall_state.get(key)
                    if wall is not None:
                        wall[2] += size
                    if key not in self._ev_vis:
                        levels = self.book.asks if passive == "A" else self.book.bids
                        self._ev_vis[key] = levels.get(price, 0)
                    self._ev_traded[key] = self._ev_traded.get(key, 0) + size
            else:
                if action == "A" and order_id > self._max_oid:
                    self._max_oid = order_id
                self.book.apply(action, side, price, size, order_id)
            if flags & F_LAST:
                self.flow.end_event()
                if self.flow.big and self.flow.big[-1] is not self._last_big:
                    self._last_big = self.flow.big[-1]
                    for series in self.bars.values():
                        series.on_big()
                if self._ev_traded:
                    self._end_ice_event(ts_ns)
                if self._ev_old:
                    for o_side, o_size in self._ev_old.items():
                        for series in self.bars.values():
                            series.on_old(o_side, o_size)
                        if o_size >= self.cfg.old_min:
                            self.olds.append(OldOrder(ts_ns, o_side, self._ev_old_px, o_size))
                    self._ev_old.clear()

    def _track_walls(self, walls: list[tuple[str, int, int]], now_ns: int) -> None:
        """Remember since when each large level stands and report how it ended."""
        current = {(side, price): size for side, price, size in walls}
        for key, size in current.items():
            st = self.wall_state.get(key)
            if st is None:
                self.wall_state[key] = [now_ns, size, 0]
            elif size > st[1]:
                st[1] = size
        for key in [k for k in self.wall_state if k not in current]:
            side, price = key
            st = self.wall_state[key]
            now_size = (self.book.asks if side == "A" else self.book.bids).get(price, 0)
            if now_size >= 0.5 * st[1]:
                continue                  # still resting, just not among the largest right now
            del self.wall_state[key]
            age = (now_ns - st[0]) / NS
            if age >= self.cfg.wall_min_age_s:
                kind = "filled" if st[2] >= 0.5 * st[1] else "pulled"
                self.wall_ends.append(WallEnd(now_ns, side, price, st[1], st[2], age, kind))

    def _end_ice_event(self, ts_ns: int) -> None:
        """Hidden size = traded beyond what was visible (tested on NQ, see tools/iceberg_probe.py)."""
        for (side, price), traded in self._ev_traded.items():
            visible = self._ev_vis.get((side, price), 0)
            if traded - visible >= self.cfg.ice_min:
                levels = self.book.asks if side == "A" else self.book.bids
                self.ices.append(Ice(ts_ns, side, price, traded - visible, traded, visible,
                                     levels.get(price, 0)))
                for series in self.bars.values():
                    series.on_ice(traded - visible)
        self._ev_traded.clear()
        self._ev_vis.clear()

    # ------------------------------------------------------------- readers
    def view(self, range_ticks: int = 150) -> MarketView:
        with self.lock:
            b = self.book
            bb, ba = b.best_bid(), b.best_ask()
            flow = self.flow
            ref = None
            if bb is not None and ba is not None:
                ref = (bb + ba) // 2
            elif flow.last_price is not None:
                ref = flow.last_price
            tick = self.cfg.tick_int
            bids: dict[int, int] = {}
            asks: dict[int, int] = {}
            vap: dict[int, tuple[int, int]] = {}
            walls: list[tuple[str, float, int]] = []
            wall_info: dict[tuple[str, int], tuple[float, int]] = {}
            if ref is not None:
                lo = ref - range_ticks * tick
                hi = ref + range_ticks * tick
                # keys are tick indices (price / tick), exact integers
                bids = {round(p / tick): s for p, s in b.bids.items() if lo <= p <= hi}
                asks = {round(p / tick): s for p, s in b.asks.items() if lo <= p <= hi}
                vap = {round(p / tick): (v[0], v[1]) for p, v in flow.vap.items() if lo <= p <= hi}
                walls_int = self._walls(ref)
                if self.ts_ns:
                    self._track_walls(walls_int, self.ts_ns)
                walls = [(s_, to_float(p_), z_) for s_, p_, z_ in walls_int]
                wall_info = {(s_, round(p_ / tick)): ((self.ts_ns - self.wall_state[(s_, p_)][0]) / NS,
                                                      self.wall_state[(s_, p_)][2])
                             for s_, p_, _ in walls_int if (s_, p_) in self.wall_state}
            now = self.ts_ns or time.time_ns()
            prof = flow.profile()
            since = now - self.cfg.ice_minutes * 60 * NS
            ice = [i for i in self.ices if i.ts_ns >= since]
            ice_at: dict[tuple[str, int], int] = {}
            for i in ice:
                k = (i.side, round(i.price / tick))
                ice_at[k] = ice_at.get(k, 0) + i.hidden
            return MarketView(
                name=self.cfg.name,
                status=self._status_now(),
                ts_ns=self.ts_ns,
                wall_ns=self.wall_ns,
                tick=self.cfg.tick,
                best_bid=to_float(bb) if bb is not None else None,
                best_ask=to_float(ba) if ba is not None else None,
                bid_size=b.bids.get(bb, 0) if bb is not None else 0,
                ask_size=b.asks.get(ba, 0) if ba is not None else 0,
                last=to_float(flow.last_price) if flow.last_price is not None else None,
                cvd=flow.cvd,
                volume=flow.volume,
                delta_1m=flow.delta_since(now, 60),
                delta_5m=flow.delta_since(now, 300),
                profile=tuple(to_float(x) for x in prof) if prof else None,
                bids=bids, asks=asks, vap=vap, walls=walls,
                tape=list(flow.tape)[-80:],
                big=flow.recent_big(now, 15),
                cvd_series=list(flow.cvd_series)[-1800:],
                ice=ice, ice_at=ice_at,
                bars={sec: series.snapshot(60) for sec, series in self.bars.items()},
                wall_info=wall_info,
                wall_ends=[w for w in self.wall_ends if w.ts_ns >= now - 900 * NS],
                olds=[o for o in self.olds if o.ts_ns >= now - 900 * NS],
                loading=self.loading,
                lag_ms=self.lag_ms if self.status == "LIVE" else None, lag_max_ms=self.lag_max_ms,
                message=self.message + (" | book flagged maybe-bad" if self.bad_book else ""),
            )

    def _status_now(self) -> str:
        if self.status in ("LIVE", "SIM") and self.wall_ns:
            if time.time_ns() - self.wall_ns > 10 * NS:
                return "QUIET"
        return self.status

    def _walls(self, ref: int) -> list[tuple[str, int, int]]:
        """Largest resting levels near the market that stand out from the rest."""
        cfg = self.cfg
        rng = cfg.wall_range_ticks * cfg.tick_int
        out: list[tuple[str, int, int]] = []
        bb, ba = self.book.best_bid(), self.book.best_ask()
        for side, levels, touch in (("B", self.book.bids, bb), ("A", self.book.asks, ba)):
            near = [(p, s) for p, s in levels.items() if abs(p - ref) <= rng]
            if len(near) < 5 or touch is None:
                continue
            med = statistics.median(s for _, s in near)
            skip = cfg.wall_skip_ticks * cfg.tick_int
            big = [(p, s) for p, s in near
                   if s >= cfg.wall_mult * med and abs(p - touch) >= skip]
            big.sort(key=lambda x: -x[1])
            out += [(side, p, s) for p, s in big[: cfg.walls_per_side]]
        return out
