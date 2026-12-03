"""Buy a period of futures trades once and turn it into one-minute delta bars.

Question: which data does the delta test need? Only trades with the aggressor
side, not the order book. This tool downloads the `trades` schema for one
continuous symbol and writes one row per UTC minute:
  ts (minute start, UTC), open, high, low, close, buy, sell, volume, trades
buy = volume with the buyer as aggressor, sell = with the seller as aggressor.

Method: the cost is printed first and compared with --max-usd; nothing is
downloaded above that limit. The raw file is cached, so a second run is free.

Caveats: continuous symbol by volume roll, so prices jump on roll days (the
delta does not). Trades without an aggressor side (side N) count in volume
only. The API key comes from DATABENTO_API_KEY and is never printed.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent.parent
MIN_NS = 60 * 1_000_000_000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="GLBX.MDP3")
    ap.add_argument("--symbol", default="YM.v.0")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--max-usd", type=float, required=True, help="refuse to download above this cost")
    ap.add_argument("--out", required=True, help="parquet file for the minute bars")
    args = ap.parse_args()

    import databento as db

    tag = f"{args.symbol}_{args.start}_{args.end}".replace(".", "-")
    raw = HERE / "data" / "history" / f"{tag}_trades.dbn.zst"
    if not raw.exists():
        client = db.Historical()
        kw = dict(dataset=args.dataset, symbols=[args.symbol], stype_in="continuous", schema="trades",
                  start=args.start, end=args.end)
        cost = client.metadata.get_cost(**kw)
        print(f"cost {cost:.2f} USD (limit {args.max_usd:.2f})")
        if cost > args.max_usd:
            print("above the limit, nothing downloaded")
            return 2
        raw.parent.mkdir(parents=True, exist_ok=True)
        client.timeseries.get_range(**kw, path=str(raw))
    print("raw file:", raw, f"{raw.stat().st_size / 1e6:.0f} MB")

    parts = []
    n_total = 0
    for chunk in db.DBNStore.from_file(str(raw)).to_ndarray(count=2_000_000):
        act = chunk["action"]
        is_t = (act == b"T") if act.dtype.kind == "S" else (act == ord("T"))
        chunk = chunk[is_t]
        side = chunk["side"]
        is_b = (side == b"B") if side.dtype.kind == "S" else (side == ord("B"))
        is_a = (side == b"A") if side.dtype.kind == "S" else (side == ord("A"))
        size = chunk["size"].astype(np.int64)
        df = pd.DataFrame({
            "minute": chunk["ts_event"].astype(np.int64) // MIN_NS,
            "price": chunk["price"].astype(np.int64) / 1e9,
            "buy": np.where(is_b, size, 0), "sell": np.where(is_a, size, 0), "volume": size,
        })
        n_total += len(df)
        g = df.groupby("minute", sort=True)
        parts.append(pd.DataFrame({
            "open": g["price"].first(), "high": g["price"].max(), "low": g["price"].min(), "close": g["price"].last(),
            "buy": g["buy"].sum(), "sell": g["sell"].sum(), "volume": g["volume"].sum(), "trades": g["price"].size(),
        }))
    bars = pd.concat(parts)
    # a minute can straddle two chunks: merge those rows
    bars = bars.groupby(level=0, sort=True).agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
        buy=("buy", "sum"), sell=("sell", "sum"), volume=("volume", "sum"), trades=("trades", "sum"))
    bars.index = pd.to_datetime(bars.index * MIN_NS, utc=True)
    bars.index.name = "ts"
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    bars.to_parquet(out)
    print(f"{n_total:,} trades -> {len(bars):,} minute bars, {bars.index[0]} .. {bars.index[-1]}")
    print(f"volume {int(bars.volume.sum()):,}, buy {int(bars.buy.sum()):,}, sell {int(bars.sell.sum()):,}, "
          f"no side {int((bars.volume - bars.buy - bars.sell).sum()):,}")
    print("bars:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
