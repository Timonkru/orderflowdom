"""Live MBO feed from Databento (CME Globex, Eurex EOBI, ...).

One thread per dataset. Subscribes with snapshot=True so the full book is
rebuilt on every (re)connect. On any disconnect the book is cleared and the
session reconnects after a pause; nothing is ever sent to the exchange.

Optional recording: with record_dir set, the raw stream of every connection
is written zstd-compressed to <record_dir>/<dataset>/<UTC date>_<time>.dbn.zst.
Each file starts with the gateway's book snapshot, so it replays on its own
(run.py --replay). Once a day at rotate_utc the session is reconnected on
purpose, so every day gets a file that starts with a fresh snapshot.

Needs DATABENTO_API_KEY and a live license for the dataset.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..market import Market

log = logging.getLogger("orderflow.databento")


def _char(x) -> str:
    """Normalise Databento action/side values (enum, str or int) to one char."""
    v = getattr(x, "value", x)
    if isinstance(v, int):
        return chr(v)
    return str(v)[:1]


class DatabentoFeed(threading.Thread):
    def __init__(self, dataset: str, markets: list[Market], reconnect_s: float = 5.0,
                 record_dir: Path | None = None, rotate_utc: str = "22:05") -> None:
        super().__init__(daemon=True, name=f"databento-{dataset}")
        self.dataset = dataset
        self.by_symbol = {m.cfg.symbol: m for m in markets}
        self.by_iid: dict[int, Market] = {}
        self.reconnect_s = reconnect_s
        self.record_dir = record_dir
        self.rotate_utc = rotate_utc
        self._rec_file = None
        self._rec_stream = None
        self._rec_path: Path | None = None
        self._rec_flushed = 0.0
        self.stop_event = threading.Event()
        self.client = None

    # ------------------------------------------------------------- callbacks
    def _on_record(self, rec) -> None:
        import databento as db

        # runs on the same thread that writes the recording: flush it every few seconds,
        # so a crash loses seconds, not the session
        if self._rec_stream is not None and time.monotonic() - self._rec_flushed > 5.0:
            self._rec_flushed = time.monotonic()
            try:
                self._rec_stream.flush()
                self._rec_file.flush()
            except Exception:
                log.exception("flushing recording failed")
        if isinstance(rec, db.MBOMsg):
            m = self.by_iid.get(rec.instrument_id)
            if m is not None:
                m.apply_mbo(rec.ts_event, _char(rec.action), _char(rec.side),
                            rec.price, rec.size, rec.order_id, int(rec.flags))
        elif isinstance(rec, db.SymbolMappingMsg):
            m = self.by_symbol.get(rec.stype_in_symbol)
            if m is not None:
                old = [k for k, v in self.by_iid.items() if v is m]
                for k in old:
                    del self.by_iid[k]
                self.by_iid[rec.instrument_id] = m
                if old and old != [rec.instrument_id]:
                    m.reset_book()   # contract roll: new instrument, new book
                log.info("%s -> %s (instrument %s)", rec.stype_in_symbol,
                         rec.stype_out_symbol, rec.instrument_id)
                m.set_status("LIVE", f"{rec.stype_out_symbol}")
        elif isinstance(rec, db.ErrorMsg):
            log.error("gateway error: %s", rec.err)
            for m in self.by_symbol.values():
                m.set_status("ERROR", str(rec.err))
        elif isinstance(rec, db.SystemMsg):
            log.debug("system: %s", rec.msg)

    def _on_exception(self, exc: Exception) -> None:
        log.exception("callback failed: %s", exc)

    # ------------------------------------------------------------- recording
    def _open_recording(self) -> None:
        if self.record_dir is None:
            return
        import zstandard

        folder = self.record_dir / self.dataset
        folder.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        self._rec_path = folder / f"{now:%Y-%m-%d}_{now:%H%M%S}.dbn.zst"
        self._rec_file = open(self._rec_path, "wb")
        self._rec_stream = zstandard.ZstdCompressor(level=3).stream_writer(self._rec_file)
        self.client.add_stream(self._rec_stream, self._on_exception)
        log.info("recording %s to %s", self.dataset, self._rec_path)

    def _close_recording(self) -> None:
        path = self._rec_path
        for obj in (self._rec_stream, self._rec_file):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                log.exception("closing recording failed")
        self._rec_stream = self._rec_file = self._rec_path = None
        # a connection that never delivered data leaves a header-only file
        if path is not None and path.exists() and path.stat().st_size < 4096:
            path.unlink()

    def _seconds_to_rotation(self) -> float | None:
        """Seconds until the next planned reconnect, None if rotation is off."""
        if self.record_dir is None or not self.rotate_utc:
            return None
        hh, mm = (int(x) for x in self.rotate_utc.split(":")[:2])
        now = datetime.now(timezone.utc)
        nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if nxt <= now + timedelta(seconds=30):
            nxt += timedelta(days=1)
        return (nxt - now).total_seconds()

    # ------------------------------------------------------------------ loop
    def run(self) -> None:
        import databento as db

        stypes = {m.cfg.stype for m in self.by_symbol.values()}
        pause = self.reconnect_s
        while not self.stop_event.is_set():
            for m in self.by_symbol.values():
                m.reset_book()
                m.set_status("WAIT", "connecting")
            started = time.monotonic()
            planned = False
            try:
                self.client = db.Live()
                for stype in stypes:
                    syms = [s for s, m in self.by_symbol.items() if m.cfg.stype == stype]
                    self.client.subscribe(dataset=self.dataset, schema="mbo", symbols=syms,
                                          stype_in=stype, snapshot=True)
                self.client.add_callback(self._on_record, self._on_exception)
                self._open_recording()
                self.client.start()
                timeout = self._seconds_to_rotation()
                self.client.block_for_close(timeout=timeout)
                planned = timeout is not None and time.monotonic() - started >= timeout - 1
                reason = "daily file rotation" if planned else "connection closed"
            except Exception as exc:   # license missing, network down, ...
                reason = f"{type(exc).__name__}: {exc}"
                log.error("%s: %s", self.dataset, reason)
            self._close_recording()
            for m in self.by_symbol.values():
                m.set_status("STALE", reason.splitlines()[0][:200])
            if planned:
                continue
            # back off while connections fail right away (no license, bad key, network down)
            pause = self.reconnect_s if time.monotonic() - started > 60 else min(pause * 2, 120.0)
            if self.stop_event.wait(pause):
                break

    def stop(self) -> None:
        self.stop_event.set()
        if self.client is not None:
            try:
                self.client.stop()
            except Exception:
                pass
