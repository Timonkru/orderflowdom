"""Historical replay check of the live code path against Databento's own book.

Question: does our MBO book (DatabentoFeed._on_record -> Market -> OrderBook)
reproduce the exchange book that Databento publishes as mbp-10, and does our
trade flow match its trade records?

Method: download NQ MBO and mbp-10 for the same window, starting at UTC
midnight (the only point with a full-book snapshot). Feed every MBO record
through the same callback the live feed uses. After each packet (same
ts_recv, last record flagged F_LAST) compare against the last mbp-10 record
of that packet: top of book on every 10th packet, all 10 levels (price,
size, order count) on every 100th. Trades: total volume and buy-minus-sell
from mbp-10 trade records versus our FlowStats.

Caveats: overnight window (Asia session), not the US open; one day, one
instrument. Costs about 0.71 USD the first time (files are cached in
data/replay). The API key comes from DATABENTO_API_KEY and is never printed.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import databento as db  # noqa: E402

from orderflow.bridge import render  # noqa: E402
from orderflow.feeds.databento_feed import DatabentoFeed  # noqa: E402
from orderflow.market import F_LAST, F_SNAPSHOT, FeedConfig, Market  # noqa: E402

UNDEF = 2**63 - 1


def fetch(schema: str, args, out: Path, start: str | None = None, end: str | None = None) -> Path:
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    client = db.Historical()
    kw = dict(dataset=args.dataset, symbols=[args.symbol], stype_in="continuous",
              schema=schema, start=start or args.start, end=end or args.end)
    print(f"{schema}: cost {client.metadata.get_cost(**kw):.4f} USD, downloading ...")
    client.timeseries.get_range(**kw, path=str(out))
    return out


def load_mbp10(path: Path):
    """Last F_LAST mbp-10 record per ts_recv, plus trade totals."""
    store = db.DBNStore.from_file(str(path))
    ts, books = [], []
    volume = buy = sell = 0
    for chunk in store.to_ndarray(count=500_000):
        act = chunk["action"]
        trades = chunk[(act == ord("T")) | (act == b"T")] if act.dtype.kind == "S" else chunk[act == ord("T")]
        trades = trades[(trades["flags"] & F_SNAPSHOT) == 0]
        volume += int(trades["size"].sum())
        side = trades["side"]
        is_b = (side == b"B") if side.dtype.kind == "S" else (side == ord("B"))
        is_a = (side == b"A") if side.dtype.kind == "S" else (side == ord("A"))
        buy += int(trades["size"][is_b].sum())
        sell += int(trades["size"][is_a].sum())
        last = chunk[(chunk["flags"] & F_LAST) != 0]
        cols = []
        for i in range(10):
            for f in ("bid_px", "bid_sz", "bid_ct", "ask_px", "ask_sz", "ask_ct"):
                cols.append(last[f"{f}_{i:02d}"].astype(np.int64))
        ts.append(last["ts_recv"].astype(np.int64))
        books.append(np.stack(cols, axis=1))
    ts = np.concatenate(ts)
    books = np.concatenate(books)
    # keep the last record of every ts_recv
    keep = np.append(ts[1:] != ts[:-1], True)
    return ts[keep], books[keep], volume, buy, sell


def our_levels(book, n=10):
    bids = sorted(book.bids.items(), key=lambda x: -x[0])[:n]
    asks = sorted(book.asks.items(), key=lambda x: x[0])[:n]
    out = []
    for i in range(n):
        bp, bs = bids[i] if i < len(bids) else (UNDEF, 0)
        ap, as_ = asks[i] if i < len(asks) else (UNDEF, 0)
        bc = book.order_count["B"].get(bp, 0)
        ac = book.order_count["A"].get(ap, 0)
        out += [bp, bs, bc, ap, as_, ac]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="GLBX.MDP3")
    ap.add_argument("--symbol", default="NQ.v.0")
    ap.add_argument("--start", default="2026-11-25T00:00")
    ap.add_argument("--end", default="2026-11-25T02:00")
    ap.add_argument("--mbp-start", default=None,
                    help="start of the mbp-10 comparison window (default: same as --start); "
                         "MBO must start at UTC midnight, the comparison book need not")
    ap.add_argument("--mbp-end", default=None, help="end of the comparison window (default: --end)")
    ap.add_argument("--mbo-files", default=None,
                    help="glob of cached MBO files to use instead of downloading (time order by name)")
    ap.add_argument("--name", default="NQ")
    ap.add_argument("--tick", type=float, default=0.25)
    ap.add_argument("--screenshot", default="", help="save a DOM window screenshot here")
    args = ap.parse_args()

    tag = f"{args.symbol}_{args.start}_{args.end}".replace(":", "").replace(".", "-")
    ddir = HERE / "data" / "replay"
    if args.mbo_files:
        import glob
        mbo_paths = [Path(f) for f in sorted(glob.glob(args.mbo_files))]
        assert mbo_paths, "no MBO files match"
    else:
        mbo_paths = [fetch("mbo", args, ddir / f"{tag}_mbo.dbn.zst")]
    partial = bool(args.mbp_start or args.mbp_end)
    mbp_tag = tag if not partial else (f"{args.symbol}_{args.mbp_start or args.start}_{args.mbp_end or args.end}"
                                       .replace(":", "").replace(".", "-"))
    mbp_path = fetch("mbp-10", args, ddir / f"{mbp_tag}_mbp10.dbn.zst", args.mbp_start, args.mbp_end)

    t0 = time.time()
    ref_ts, ref_books, ref_vol, ref_buy, ref_sell = load_mbp10(mbp_path)
    print(f"mbp-10: {len(ref_ts):,} packets, trade volume {ref_vol:,}, buy-sell {ref_buy - ref_sell:+,}"
          f"  ({time.time() - t0:.0f} s)")

    cfg = FeedConfig(name=args.name, dataset=args.dataset, symbol=args.symbol, tick=args.tick,
                     big_print=20, wall_range_ticks=160)
    market = Market(cfg)
    feed = DatabentoFeed(args.dataset, [market])
    win_lo, win_hi = int(ref_ts[0]), int(ref_ts[-1])
    win_vol = win_delta = 0      # our trades inside the comparison window

    j = 0                     # pointer into ref_ts
    packets = tob_n = tob_bad = full_n = full_bad = 0
    examples: list[str] = []
    cur_ts = None
    last_flags = 0
    n_rec = 0
    t0 = time.time()

    def compare(ts: int) -> None:
        nonlocal j, packets, tob_n, tob_bad, full_n, full_bad
        packets += 1
        while j < len(ref_ts) and ref_ts[j] < ts:
            j += 1
        if j >= len(ref_ts) or ref_ts[j] != ts:
            return
        ref = ref_books[j]
        if packets % 10 == 0:
            b = market.book
            bb, ba = b.best_bid(), b.best_ask()
            mine = [bb or UNDEF, b.bids.get(bb, 0), ba or UNDEF, b.asks.get(ba, 0)]
            theirs = [int(ref[0]), int(ref[1]), int(ref[3]), int(ref[4])]
            tob_n += 1
            if mine != theirs:
                tob_bad += 1
                if len(examples) < 5:
                    examples.append(f"TOB ts {ts}: ours {mine} vs databento {theirs}")
        if packets % 100 == 0:
            full_n += 1
            mine = our_levels(market.book)
            if mine != [int(x) for x in ref]:
                full_bad += 1
                if len(examples) < 5:
                    diff = [i for i, (a, b2) in enumerate(zip(mine, ref)) if a != b2][:4]
                    examples.append(f"L10 ts {ts}: first diffs at {diff}: ours "
                                    f"{[mine[i] for i in diff]} vs {[int(ref[i]) for i in diff]}")

    done = False
    for mbo_path in mbo_paths:
        if done:
            break
        for rec in db.DBNStore.from_file(str(mbo_path)):
            if isinstance(rec, db.MBOMsg):
                if not feed.by_iid:
                    feed.by_iid[rec.instrument_id] = market
                    market.set_status("REPLAY", f"{args.symbol} {args.start} UTC")
                if cur_ts is not None and rec.ts_recv != cur_ts and last_flags & F_LAST:
                    compare(cur_ts)
                if rec.ts_recv > win_hi:
                    done = True
                    break
                cur_ts, last_flags = rec.ts_recv, int(rec.flags)
                n_rec += 1
                if rec.ts_recv >= win_lo and not int(rec.flags) & F_SNAPSHOT:
                    a, sd = str(rec.action)[-1], str(rec.side)[-1]
                    if a == "T":
                        win_vol += rec.size
                        win_delta += rec.size if sd == "B" else -rec.size if sd == "A" else 0
            feed._on_record(rec)
    if cur_ts is not None and last_flags & F_LAST:
        compare(cur_ts)

    flow = market.flow
    flow.end_event()
    print(f"mbo: {n_rec:,} records, {packets:,} packets  ({time.time() - t0:.0f} s)")
    print(f"top of book : {tob_n:,} checks, {tob_bad:,} mismatches")
    print(f"10 levels   : {full_n:,} checks, {full_bad:,} mismatches")
    print(f"trade volume in window: ours {win_vol:,} vs databento {ref_vol:,}")
    print(f"buy - sell in window  : ours {win_delta:+,} vs databento {ref_buy - ref_sell:+,}")
    print(f"open orders : {len(market.book.orders):,}, levels bid {len(market.book.bids)} ask {len(market.book.asks)}")
    for e in examples:
        print("  ", e)

    view = market.view(range_ticks=160)
    print("bridge file (first lines):")
    for line in render(view).splitlines()[:8]:
        print("  ", line)

    if args.screenshot:
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
        from PySide6.QtWidgets import QApplication
        from orderflow.gui import MainWindow
        app = QApplication.instance() or QApplication([])
        win = MainWindow([market])
        win.timer.stop()
        win.show()
        win.refresh()
        app.processEvents()
        win.grab().save(args.screenshot)
        print("screenshot:", args.screenshot)
    return 0


if __name__ == "__main__":
    sys.exit(main())
