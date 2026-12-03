"""Iceberg probe on cached MBO data (no cost).

Question: how do iceberg (display-quantity) orders show up in Databento CME
MBO data, and how often - overnight versus the US cash session?

Method: rebuild the book record by record over all cached files of one day
(first file starts at UTC midnight = full-book snapshot). Per trade event
(records up to F_LAST), at the traded price on the passive side:
  1 hidden fill   traded size > visible size before the event
  2 refill        after a resting order is eaten by a trade, a new order (or
                  the same id) appears at that price within 50 ms; benchmark =
                  the same rate after a plain cancel without trade
  3 absorption    per price: total traded vs largest size visible right before
                  any trade at that price
Split by session (UTC): Asia 00:00-08:00, Europe 08:00-14:30, US 14:30-.

Caveats: one day of NQ; venue semantics inferred from data, not from the
CME spec; implied (spread) liquidity is not in MBO and can look like hidden
size; Eurex (FDAX) not covered.
"""
from __future__ import annotations

import glob
import sys
from collections import Counter, defaultdict
from pathlib import Path

import databento as db

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from orderflow.book import OrderBook  # noqa: E402
from orderflow.feeds.databento_feed import _char  # noqa: E402
from orderflow.market import F_LAST, F_SNAPSHOT  # noqa: E402

NS = 1_000_000_000
WIN = 50_000_000   # 50 ms


def phase(ts: int) -> str:
    m = (ts // NS // 60) % 1440
    return "Asia" if m < 8 * 60 else "Europe" if m < 14 * 60 + 30 else "US"


def main() -> int:
    day = sys.argv[1] if len(sys.argv) > 1 else "2026-11-25"
    files = sorted(glob.glob(str(HERE / "data" / "replay" / f"NQ-v-0_{day}T*_mbo.dbn.zst")))
    print("files:", [Path(f).name for f in files])
    book = OrderBook()
    orig: dict[int, int] = {}
    ev_trades: dict[tuple[str, int], int] = defaultdict(int)
    ev_vis: dict[tuple[str, int], int] = {}
    ev_eaten: list[tuple[str, int, int]] = []
    consumed: dict[tuple[str, int], tuple[int, int]] = {}
    cancelled: dict[tuple[str, int], tuple[int, int]] = {}
    st: dict[str, Counter] = defaultdict(Counter)
    absorb: dict[tuple[str, str, int], list[int]] = defaultdict(lambda: [0, 0])  # traded, max visible
    examples: list[str] = []

    for path in files:
        for rec in db.DBNStore.from_file(path):
            if not isinstance(rec, db.MBOMsg):
                continue
            flags = int(rec.flags)
            act, side = _char(rec.action), _char(rec.side)
            ts = rec.ts_event
            ph = phase(ts)
            snap = flags & F_SNAPSHOT
            if act == "A" and not snap:
                orig[rec.order_id] = rec.size
                for store, key in ((consumed, "fill"), (cancelled, "cancel")):
                    hit = store.pop((side, rec.price), None)
                    if hit is not None and ts - hit[0] <= WIN:
                        st[ph][f"{key}_readd"] += 1
                        if rec.size == hit[1]:
                            st[ph][f"{key}_readd_same"] += 1
            if act == "T" and not snap and side in ("A", "B"):
                passive = "A" if side == "B" else "B"
                key = (passive, rec.price)
                if key not in ev_vis:
                    ev_vis[key] = (book.asks if passive == "A" else book.bids).get(rec.price, 0)
                ev_trades[key] += rec.size
            elif act == "C" and not snap:
                o = book.orders.get(rec.order_id)
                if o is not None and (rec.size == 0 or rec.size >= o.size):
                    full = orig.get(rec.order_id, o.size)
                    if ev_trades:
                        ev_eaten.append((o.side, o.price, full))
                    else:
                        cancelled[(o.side, o.price)] = (ts, full)
                        st[ph]["cancel_events"] += 1
            elif act == "M" and ev_trades:
                o = book.orders.get(rec.order_id)
                if o is not None and o.price == rec.price and rec.size > o.size \
                        and (o.side, o.price) in ev_trades:
                    st[ph]["same_id_grows"] += 1
            book.apply(act, side, rec.price, rec.size, rec.order_id)

            if flags & F_LAST and ev_trades:
                for (ps, px), qty in ev_trades.items():
                    vis = ev_vis.get((ps, px), 0)
                    s = st[ph]
                    s["levels"] += 1
                    s["volume"] += qty
                    a = absorb[(ph, ps, px)]
                    a[0] += qty
                    a[1] = max(a[1], vis)
                    if qty > vis:
                        after = (book.asks if ps == "A" else book.bids).get(px, 0)
                        s["hidden"] += 1
                        s["hidden_qty"] += qty - vis
                        if after > 0:
                            s["hidden_holds"] += 1
                        if qty - vis >= 10:
                            s["hidden_10"] += 1
                            if ph == "US" and len(examples) < 8:
                                examples.append(f"{ts}: {'ask' if ps == 'A' else 'bid'} {px / NS:.2f} "
                                                f"visible {vis}, traded {qty}, after {after}")
                for s_, p_, full in ev_eaten:
                    if (s_, p_) in ev_trades:
                        consumed[(s_, p_)] = (ts, full)
                        st[ph]["fill_events"] += 1
                ev_eaten.clear()
                ev_trades.clear()
                ev_vis.clear()

    print(f"{'session':8s} {'volume':>9s} {'levels':>8s} {'hidden':>7s} {'%':>6s} {'hid>=10':>8s} "
          f"{'holds':>6s} {'id+':>5s} {'readd fill':>11s} {'readd cancel':>13s}")
    for ph in ("Asia", "Europe", "US"):
        s = st[ph]
        lv = max(1, s["levels"])
        rf = s["fill_readd"] / max(1, s["fill_events"])
        rc = s["cancel_readd"] / max(1, s["cancel_events"])
        print(f"{ph:8s} {s['volume']:9,d} {s['levels']:8,d} {s['hidden']:7,d} {s['hidden'] / lv:6.2%} "
              f"{s['hidden_10']:8,d} {s['hidden_holds']:6,d} {s['same_id_grows']:5d} "
              f"{rf:6.1%} n={s['fill_events']:<6d} {rc:6.1%} n={s['cancel_events']}")
    for ph in ("Europe", "US"):
        top = [(k[1], k[2] / NS, v[0], v[1]) for k, v in absorb.items() if k[0] == ph and v[0] >= 50]
        top.sort(key=lambda x: -(x[2] / max(1, x[3])))
        print(f"absorption {ph} (traded >= 50; ratio traded / max visible), top 6:")
        for side, px, traded, vis in top[:6]:
            print(f"   {'ask' if side == 'A' else 'bid'} {px:.2f}: traded {traded}, max visible {vis}, "
                  f"x{traded / max(1, vis):.1f}")
        ratios = [v[0] / max(1, v[1]) for k, v in absorb.items() if k[0] == ph and v[0] >= 50]
        if ratios:
            ratios.sort()
            print(f"   levels with >= 50 traded: {len(ratios)}, median ratio {ratios[len(ratios) // 2]:.1f}")
    print("US examples hidden >= 10:")
    for e in examples:
        print("  ", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
