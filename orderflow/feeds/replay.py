"""Replay feed: plays recorded or purchased MBO files like a live feed.

Records go through the same callback as the live Databento feed
(DatabentoFeed._on_record), paced by their exchange timestamps. Everything
before `start_utc` is applied at full speed, so the book is complete when
pacing starts (files must begin at a full-book snapshot: purchased files at
UTC midnight, recorded files at every connect).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ..market import F_SNAPSHOT, Market
from .databento_feed import DatabentoFeed

log = logging.getLogger("orderflow.replay")


class ReplayFeed(threading.Thread):
    def __init__(self, markets: list[Market], files: list[Path], speed: float = 1.0,
                 start_utc: str | None = None, loop: bool = False) -> None:
        super().__init__(daemon=True, name="replay-" + "+".join(m.cfg.name for m in markets))
        self.markets = markets
        self.files = files
        self.speed = max(0.01, speed)
        self.start_utc = start_utc
        self.loop = loop
        self.stop_event = threading.Event()
        self.feed = DatabentoFeed(markets[0].cfg.dataset, markets)
        self.done = False

    def _start_ns(self, first_ts: int) -> int:
        if not self.start_utc:
            return first_ts
        day = datetime.fromtimestamp(first_ts / 1e9, timezone.utc).date()
        hh, mm = (int(x) for x in self.start_utc.split(":")[:2])
        return int(datetime(day.year, day.month, day.day, hh, mm, tzinfo=timezone.utc).timestamp()) * 1_000_000_000

    def _play_once(self) -> None:
        import databento as db

        for m in self.markets:
            m.reset_book()
            m.loading = True          # fast-forward: readers stay quiet (no alerts)
        self.feed.by_iid.clear()
        start_ns = None
        t_wall0 = t_ex0 = None
        for path in self.files:
            self._status(f"{path.name}")
            store = db.DBNStore.from_file(str(path))
            if start_ns is None:
                # the file's own start time: snapshot records carry the (older) time the order was placed
                start_ns = self._start_ns(int(store.metadata.start))
            for rec in store:
                if self.stop_event.is_set():
                    return
                if isinstance(rec, db.MBOMsg):
                    # purchased single-symbol files carry no symbol mapping record
                    if not self.feed.by_iid and len(self.markets) == 1:
                        self.feed.by_iid[rec.instrument_id] = self.markets[0]
                    ts = rec.ts_event
                    if ts >= start_ns and not int(rec.flags) & F_SNAPSHOT:
                        if t_wall0 is None:
                            t_wall0, t_ex0 = time.monotonic(), ts
                            for m in self.markets:
                                m.loading = False
                        due = (ts - t_ex0) / 1e9 / self.speed
                        lag = due - (time.monotonic() - t_wall0)
                        if lag > 0.002:
                            if self.stop_event.wait(lag):
                                return
                self.feed._on_record(rec)
                if isinstance(rec, db.SymbolMappingMsg):   # the live callback sets LIVE on mappings
                    self._status(f"{path.name}")

    def _status(self, msg: str) -> None:
        for m in self.markets:
            m.set_status("REPLAY", msg)

    def run(self) -> None:
        try:
            while not self.stop_event.is_set():
                self._play_once()
                if not self.loop:
                    break
        except Exception as exc:
            log.exception("replay failed")
            for m in self.markets:
                m.set_status("ERROR", f"replay: {exc}")
            return
        self.done = True
        for m in self.markets:
            m.loading = False
        if not self.stop_event.is_set():
            self._status("end of replay")

    def stop(self) -> None:
        self.stop_event.set()


def purchased_files(data_dir: Path, symbol: str, day: str) -> list[Path]:
    """Purchased single-symbol files of one day (tools/replay_check.py naming), in time order."""
    tag = symbol.replace(".", "-")
    return sorted((data_dir / "replay").glob(f"{tag}_{day}T*_mbo.dbn.zst"))


def recorded_files(data_dir: Path, dataset: str, day: str) -> list[Path]:
    """Live recordings of one dataset and UTC day (Recorder naming), in time order."""
    return sorted((data_dir / "live" / dataset).glob(f"{day}_*.dbn.zst"))
