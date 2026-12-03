"""MT5 bridge: writes one small text file per feed into MT5's common folder.

MQL5 indicators cannot open sockets, but they can read files from
%APPDATA%/MetaQuotes/Terminal/Common/Files with FILE_COMMON. The file is
written to a temp name and swapped in atomically, so the indicator never
reads half a file. Format (one record per line, comma separated):

  H,<version>,<feed>,<unix_ms of last exchange event>,<status>,<unix_ms written>
  Q,<last>,<bid>,<ask>,<bid_size>,<ask_size>
  D,<cvd>,<delta_1m>,<delta_5m>,<session_volume>
  L,<poc>,<vah>,<val>
  W,<B|A>,<price>,<size>            resting walls near the market
  P,<unix_ms>,<price>,<size>,<B|A>   big prints, last 15 minutes
  I,<unix_ms>,<B|A>,<price>,<hidden>,<traded>   iceberg fills (passive side), last ice_minutes
  T,<lag_ms>,<lag_max_ms>            feed delay exchange -> this PC, live only
  K,<bar_seconds>,<start_unix_ms>,<done 0|1>,<open>,<close>,<delta>,<volume>
                                     the running bar and the one before, for 300 s and 900 s bars

The MT5 indicator writes chart_<feed>.txt into the same folder (<feed>,<period_seconds>,<gmt_seconds>,<symbol>)
when its chart is opened, switched or clicked; the window of that market follows it.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from .market import Market, MarketView

log = logging.getLogger("orderflow.bridge")
VERSION = 2


def default_dir() -> Path:
    return Path(os.environ.get("APPDATA", ".")) / "MetaQuotes" / "Terminal" / "Common" / "Files" / "OrderflowDOM"


def _f(x: float | None) -> str:
    return "" if x is None else f"{x:.6f}".rstrip("0").rstrip(".")


def render(v: MarketView) -> str:
    lines = [
        f"H,{VERSION},{v.name},{v.ts_ns // 1_000_000},{v.status},{time.time_ns() // 1_000_000}",
        f"Q,{_f(v.last)},{_f(v.best_bid)},{_f(v.best_ask)},{v.bid_size},{v.ask_size}",
        f"D,{v.cvd},{v.delta_1m},{v.delta_5m},{v.volume}",
    ]
    if v.profile:
        lines.append("L," + ",".join(_f(x) for x in v.profile))
    for side, price, size in v.walls:
        lines.append(f"W,{side},{_f(price)},{size}")
    for p in v.big[-20:]:
        lines.append(f"P,{p.ts_ns // 1_000_000},{_f(p.price / 1e9)},{p.size},{p.side}")
    if v.lag_ms is not None:
        lines.append(f"T,{v.lag_ms:.0f},{v.lag_max_ms:.0f}")
    for sec, bars in sorted(v.bars.items()):
        for b in bars[-2:]:
            lines.append(f"K,{sec},{b.start_ns // 1_000_000},{1 if b.done else 0},{_f(b.open / 1e9)},"
                         f"{_f(b.close / 1e9)},{b.delta},{b.volume}")
    for i in v.ice[-10:]:
        lines.append(f"I,{i.ts_ns // 1_000_000},{i.side},{_f(i.price / 1e9)},{i.hidden},{i.traded}")
    return "\n".join(lines) + "\n"


def write_atomic(path: Path, text: str) -> bool:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="ascii", errors="replace")
    try:
        os.replace(tmp, path)
        return True
    except PermissionError:      # MT5 is reading right now; next cycle wins
        return False


class Bridge(threading.Thread):
    def __init__(self, markets: list[Market], out_dir: Path | None = None, interval_ms: int = 500) -> None:
        super().__init__(daemon=True, name="mt5-bridge")
        self.markets = markets
        self.dir = out_dir or default_dir()
        self.interval = interval_ms / 1000
        self.stop_event = threading.Event()
        self.writes = 0

    def run(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        log.info("bridge writing to %s", self.dir)
        while not self.stop_event.wait(self.interval):
            for m in self.markets:
                try:
                    if write_atomic(self.dir / f"{m.cfg.name}.txt", render(m.view(range_ticks=m.cfg.wall_range_ticks))):
                        self.writes += 1
                except Exception:
                    log.exception("bridge write failed for %s", m.cfg.name)

    def stop(self) -> None:
        self.stop_event.set()
