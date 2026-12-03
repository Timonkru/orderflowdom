"""OrderflowDOM launcher.

  python run.py --sim                      simulated feeds (no data cost), window + MT5 bridge
  python run.py                            live Databento feeds (needs a live license)
  python run.py --replay 2026-11-25        replay cached files of that UTC day like live data
  python run.py --replay 2026-11-25 --start 14:25 --speed 5
  python run.py --no-gui                   bridge only (feeds MT5, no window)
  python run.py --feeds NQ FDAX            only these feeds
  python run.py --no-record                live without recording
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from collections import defaultdict
from pathlib import Path

from orderflow.bridge import Bridge
from orderflow.eventlog import EventLog
from orderflow.market import FeedConfig, Market

HERE = Path(__file__).resolve().parent


def load_config(path: Path) -> tuple[dict, list[tuple[FeedConfig, dict]]]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))   # tolerate a BOM (Notepad, PowerShell)
    known = set(FeedConfig.__dataclass_fields__)
    feeds = []
    for f in raw["feeds"]:
        cfg = FeedConfig(**{k: v for k, v in f.items() if k in known})
        extra = {k: v for k, v in f.items() if k not in known}
        feeds.append((cfg, extra))
    return raw, feeds


def replay_threads(markets: list[Market], data_dir: Path, day: str, speed: float,
                   start: str | None, loop: bool) -> list:
    """One replay thread per file set: live recordings per dataset, else purchased files per symbol."""
    from orderflow.feeds.replay import ReplayFeed, purchased_files, recorded_files

    threads = []
    by_ds: dict[str, list[Market]] = defaultdict(list)
    for m in markets:
        by_ds[m.cfg.dataset].append(m)
    for ds, ms in by_ds.items():
        rec = recorded_files(data_dir, ds, day)
        if rec:
            threads.append(ReplayFeed(ms, rec, speed, start, loop))
            continue
        for m in ms:
            files = purchased_files(data_dir, m.cfg.symbol, day)
            if files:
                threads.append(ReplayFeed([m], files, speed, start, loop))
            else:
                m.set_status("ERROR", f"no files for {day} in {data_dir}")
                print(f"{m.cfg.name}: no replay files for {day}", file=sys.stderr)
    return threads


def main() -> int:
    ap = argparse.ArgumentParser(description="Real order book and order flow for MT5")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--sim", action="store_true", help="simulated data instead of Databento")
    ap.add_argument("--replay", metavar="YYYY-MM-DD", help="replay cached files of this UTC day")
    ap.add_argument("--start", metavar="HH:MM", help="replay: fast-forward to this UTC time first")
    ap.add_argument("--speed", type=float, default=1.0, help="replay speed factor (default 1)")
    ap.add_argument("--loop", action="store_true", help="replay: start over at the end")
    ap.add_argument("--no-gui", action="store_true", help="run only the MT5 bridge")
    ap.add_argument("--one-window", action="store_true",
                    help="one window with a market switch instead of one window per market")
    ap.add_argument("--no-record", action="store_true", help="live: do not record the raw stream")
    ap.add_argument("--feeds", nargs="*", help="feed names to run (default: all enabled)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    raw, feeds = load_config(Path(args.config))
    chosen = [(c, e) for c, e in feeds if (args.feeds and c.name in args.feeds) or (not args.feeds and c.enabled)]
    if not chosen:
        print("no feeds selected", file=sys.stderr)
        return 2
    markets = [Market(c) for c, _ in chosen]
    data_dir = Path(raw["data_dir"]) if raw.get("data_dir") else HERE / "data"
    mode = "sim" if args.sim else "replay" if args.replay else "live"

    threads = []
    if args.sim:
        from orderflow.feeds.simulator import SimulatedFeed
        for m, (_, extra) in zip(markets, chosen):
            threads.append(SimulatedFeed(m, extra.get("sim_price", 20000.0)))
    elif args.replay:
        threads += replay_threads(markets, data_dir, args.replay, args.speed, args.start, args.loop)
        if not threads:
            return 2
    else:
        if not os.environ.get("DATABENTO_API_KEY"):
            print("DATABENTO_API_KEY is not set. Set it as a user environment variable and restart.",
                  file=sys.stderr)
            return 2
        from orderflow.feeds.databento_feed import DatabentoFeed
        by_ds: dict[str, list[Market]] = defaultdict(list)
        for m in markets:
            by_ds[m.cfg.dataset].append(m)
        record = raw.get("record", True) and not args.no_record
        threads += [DatabentoFeed(ds, ms, record_dir=(data_dir / "live") if record else None,
                                  rotate_utc=raw.get("rotate_utc", "22:05"))
                    for ds, ms in by_ds.items()]

    out_dir = Path(raw["bridge_dir"]) if raw.get("bridge_dir") else None
    bridge = Bridge(markets, out_dir, raw.get("bridge_interval_ms", 200))
    threads.append(bridge)
    if raw.get("event_log", True) and mode != "sim":
        threads.append(EventLog(markets, data_dir / "events", mode))
    for t in threads:
        t.start()

    if args.no_gui:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        from orderflow.feeds.replay import ReplayFeed
        replays = [t for t in threads if isinstance(t, ReplayFeed)]
        try:
            while True:
                bridge.join(1.0)
                if replays and not any(t.is_alive() for t in replays):
                    bridge.join(2.5)          # let the event log write its last rows
                    break                     # headless replay: stop at the end of the data
        except KeyboardInterrupt:
            pass
        code = 0
    else:
        from orderflow.gui import run_gui
        code = run_gui(markets, one_window=args.one_window)
    for t in threads:
        t.stop()
    for t in threads:
        t.join(timeout=5)
    return code


if __name__ == "__main__":
    sys.exit(main())
