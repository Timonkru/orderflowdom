"""Event log for later research: one CSV per feed and UTC day.

Rows (comma separated, first column = kind):
  S,<exchange_ms>,<wall_ms>,<bid>,<ask>,<bid_size>,<ask_size>,<last>,<cvd>,<volume>,<delta_1m>,<lag_ms>
        one state sample per second while the market sends data
  P,<exchange_ms>,<price>,<size>,<B|A>                  big print (aggressor side)
  I,<exchange_ms>,<B|A>,<price>,<hidden>,<traded>,<visible>,<after>   iceberg fill (resting side)
  C,<exchange_ms>,<contract>                             contract the feed resolved to (live only), e.g. NQZ6
  B,<bar_seconds>,<start_ms>,<open>,<high>,<low>,<close>,<buy>,<sell>,<volume>,<poc>,<big>,<ice>,<hidden>,<old_buy>,<old_sell>
        one row per finished 5 min / 15 min bar (bar starts on UTC multiples of its length)
  O,<exchange_ms>,<B|A>,<price>,<size>                   old orders triggered (stops), aggressor side
  X,<exchange_ms>,<B|A>,<price>,<size>,<filled>,<age_s>,<filled|pulled>   a large resting order level ended

Files: <dir>/<mode>/<feed>/<UTC date>.csv, mode = live, replay or sim, so
research never mixes real and replayed data. The exchange timestamp joins
these rows with the CFD log the MT5 indicator writes.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .market import Market

log = logging.getLogger("orderflow.eventlog")


def _f(x: float | None) -> str:
    return "" if x is None else f"{x:.6f}".rstrip("0").rstrip(".")


class EventLog(threading.Thread):
    def __init__(self, markets: list[Market], out_dir: Path, mode: str, interval_s: float = 1.0) -> None:
        super().__init__(daemon=True, name="event-log")
        self.markets = markets
        self.dir = out_dir / mode
        self.interval = interval_s
        self.stop_event = threading.Event()
        self._last_ts = {m.cfg.name: 0 for m in markets}       # last sampled exchange ts
        self._last_print = {m.cfg.name: 0 for m in markets}
        self._last_ice = {m.cfg.name: 0 for m in markets}
        self._contract = {m.cfg.name: "" for m in markets}
        self._last_bar = {m.cfg.name: {} for m in markets}     # bar seconds -> start of last written bar
        self._last_old = {m.cfg.name: 0 for m in markets}
        self._last_end = {m.cfg.name: 0 for m in markets}
        self.rows = 0

    def collect(self, m: Market) -> list[str]:
        """New rows for one market since the last call."""
        name = m.cfg.name
        v = m.view(range_ticks=0)
        rows: list[str] = []
        if m.status == "LIVE" and m.message and m.message.split()[0] != self._contract[name]:
            self._contract[name] = m.message.split()[0]
            rows.append(f"C,{v.ts_ns // 1_000_000},{self._contract[name]}")
        for sec, bars in v.bars.items():
            last = self._last_bar[name].get(sec, 0)
            for b in bars:
                if b.done and b.start_ns > last:
                    rows.append(f"B,{sec},{b.start_ns // 1_000_000},{_f(b.open / 1e9)},{_f(b.high / 1e9)},"
                                f"{_f(b.low / 1e9)},{_f(b.close / 1e9)},{b.buy},{b.sell},{b.volume},"
                                f"{_f(b.poc / 1e9)},{b.big},{b.ice},{b.hidden},{b.old_buy},{b.old_sell}")
                    self._last_bar[name][sec] = b.start_ns
        for o in v.olds:
            if o.ts_ns > self._last_old[name]:
                rows.append(f"O,{o.ts_ns // 1_000_000},{o.side},{_f(o.price / 1e9)},{o.size}")
        if v.olds:
            self._last_old[name] = max(self._last_old[name], v.olds[-1].ts_ns)
        for e in v.wall_ends:
            if e.ts_ns > self._last_end[name]:
                rows.append(f"X,{e.ts_ns // 1_000_000},{e.side},{_f(e.price / 1e9)},{e.size},{e.filled},"
                            f"{e.age_s:.0f},{e.kind}")
        if v.wall_ends:
            self._last_end[name] = max(self._last_end[name], v.wall_ends[-1].ts_ns)
        for p in v.big:
            if p.ts_ns > self._last_print[name]:
                rows.append(f"P,{p.ts_ns // 1_000_000},{_f(p.price / 1e9)},{p.size},{p.side}")
        if v.big:
            self._last_print[name] = max(self._last_print[name], v.big[-1].ts_ns)
        for i in v.ice:
            if i.ts_ns > self._last_ice[name]:
                rows.append(f"I,{i.ts_ns // 1_000_000},{i.side},{_f(i.price / 1e9)},{i.hidden},"
                            f"{i.traded},{i.visible},{i.after}")
        if v.ice:
            self._last_ice[name] = max(self._last_ice[name], v.ice[-1].ts_ns)
        if v.ts_ns and v.ts_ns != self._last_ts[name] and v.best_bid is not None and v.best_ask is not None:
            self._last_ts[name] = v.ts_ns
            lag = "" if v.lag_ms is None else f"{v.lag_ms:.0f}"
            rows.append(f"S,{v.ts_ns // 1_000_000},{time.time_ns() // 1_000_000},{_f(v.best_bid)},{_f(v.best_ask)},"
                        f"{v.bid_size},{v.ask_size},{_f(v.last)},{v.cvd},{v.volume},{v.delta_1m},{lag}")
        return rows

    def _write(self, m: Market, rows: list[str]) -> None:
        day = datetime.fromtimestamp((m.ts_ns or time.time_ns()) / 1e9, timezone.utc).strftime("%Y-%m-%d")
        folder = self.dir / m.cfg.name
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"{day}.csv", "a", encoding="ascii", newline="\n") as fh:
            fh.write("\n".join(rows) + "\n")
        self.rows += len(rows)

    def run(self) -> None:
        log.info("event log writing to %s", self.dir)
        while not self.stop_event.wait(self.interval):
            for m in self.markets:
                try:
                    rows = self.collect(m)
                    if rows:
                        self._write(m, rows)
                except Exception:
                    log.exception("event log failed for %s", m.cfg.name)

    def stop(self) -> None:
        self.stop_event.set()
