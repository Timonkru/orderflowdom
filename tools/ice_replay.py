"""Replay a cached day through the live code path and list iceberg marks.

Question: does the ICE detection in Market (live path) find exactly the
events the independent probe (tools/iceberg_probe.py) counted as
"hidden >= 10"? On NQ 2026-11-25 the probe found Asia 0, Europe 9, US 7.

Method: every cached MBO file of the day goes through
DatabentoFeed._on_record -> Market.apply_mbo, like live data. At the end the
DOM window is rendered offscreen (ICE marks of the last 60 minutes).

Caveats: same data as the probe, so this checks the implementation, not
whether ICE marks are useful for trading. No cost (cached files only).
"""
from __future__ import annotations

import glob
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import databento as db

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from orderflow.feeds.databento_feed import DatabentoFeed  # noqa: E402
from orderflow.market import FeedConfig, Market  # noqa: E402

NS = 1_000_000_000


def phase(ts: int) -> str:
    m = (ts // NS // 60) % 1440
    return "Asia" if m < 8 * 60 else "Europe" if m < 14 * 60 + 30 else "US"


def main() -> int:
    day = sys.argv[1] if len(sys.argv) > 1 else "2026-11-25"
    until = sys.argv[2] if len(sys.argv) > 2 else None          # e.g. 14:44 (UTC), stop there
    stop_ns = None
    if until:
        stop_ns = int(datetime.fromisoformat(f"{day}T{until}+00:00").timestamp()) * NS
    files = sorted(glob.glob(str(HERE / "data" / "replay" / f"NQ-v-0_{day}T*_mbo.dbn.zst")))
    cfg = FeedConfig(name="NQ", dataset="GLBX.MDP3", symbol="NQ.v.0", tick=0.25,
                     big_print=20, wall_range_ticks=160)
    market = Market(cfg)
    market.ices = type(market.ices)(maxlen=100_000)     # keep the whole day for counting
    feed = DatabentoFeed(cfg.dataset, [market])
    done = False
    for path in files:
        if done:
            break
        for rec in db.DBNStore.from_file(path):
            if stop_ns and isinstance(rec, db.MBOMsg) and rec.ts_event >= stop_ns:
                done = True
                break
            if isinstance(rec, db.MBOMsg) and not feed.by_iid:
                feed.by_iid[rec.instrument_id] = market
                market.set_status("REPLAY", f"{cfg.symbol} {day}")
            feed._on_record(rec)

    by_phase = Counter(phase(i.ts_ns) for i in market.ices)
    print("ICE marks:", dict(by_phase), "total", len(market.ices))
    for i in market.ices:
        t = datetime.fromtimestamp(i.ts_ns / NS, timezone.utc).strftime("%H:%M:%S")
        print(f"  {t} UTC {phase(i.ts_ns):6s} {'bid' if i.side == 'B' else 'ask'} {i.price / NS:.2f} "
              f"visible {i.visible} traded {i.traded} hidden {i.hidden} after {i.after}")

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
    from PySide6.QtWidgets import QApplication
    from orderflow.gui import MainWindow
    app = QApplication.instance() or QApplication([])
    win = MainWindow([market])
    win.timer.stop()
    win.resize(1150, 900)
    win.show()
    win.refresh()
    if until and market.ices:            # centre the ladder on the latest mark
        import time
        win.ladder.center = market.ices[-1].price / NS + 8 * cfg.tick
        win.ladder.manual_until = time.time() + 600
        win.ladder.update()
    app.processEvents()
    out = HERE / "docs" / ("screenshot_ice.png" if not until else f"screenshot_ice_{until.replace(':', '')}.png")
    win.grab().save(str(out))
    print("screenshot:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
