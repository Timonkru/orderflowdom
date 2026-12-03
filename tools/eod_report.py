"""End-of-day report: where iceberg fills happened today.

Question: at which prices did hidden size get filled during the session, on
which side, how much, and did the price hold there afterwards?

Method: reads the event log of one UTC day (data/events/<mode>/<feed>/<day>.csv),
sums the ICE rows per side and price and looks at the state samples after
each level's last fill: the level "held" if the market closed the day on the
far side of it (hidden buyer on the bid: last mid above the price).
Writes
  data/reports/<day>_eod.md        readable summary
  data/reports/ice_levels.json     machine file; gamma-seed/build_seed.py embeds
                                   it in GammaLevels_auto.pine on its next run
Prices are FUTURES prices. The Pine script shifts them to the chart with a
basis it measures itself (future minus chart, 15 minute closes).

Caveats: an ICE mark is one trade event that filled >= ice_min contracts more
than were visible; rare on NQ (16 on 2026-11-25). "Held" is measured at the
end of the log, not tick by tick. Not a signal; see docs/RESEARCH.md.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent

# feed -> (market name in the gamma Pine script, TradingView root, exchange prefix)
PINE = {"NQ": ("NQ", "NQ", "CME_MINI"), "YM": ("DOW", "YM", "CBOT_MINI"), "FDAX": ("DAX", "FDAX", "EUREX")}
MONTHS = {3: "H", 6: "M", 9: "U", 12: "Z"}


def third_friday(year: int, month: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(4 - d.weekday()) % 7)
    return d + timedelta(days=14)


def front_contract(day: date) -> tuple[str, int]:
    """Quarterly contract with the most volume on `day` (rolls about 8 days before expiry)."""
    y, m = day.year, day.month
    while True:
        qm = next(q for q in (3, 6, 9, 12, 15) if q >= m)
        if qm == 15:
            y, m = y + 1, 1
            continue
        if day <= third_friday(y, qm) - timedelta(days=8):
            return MONTHS[qm], y
        m = qm + 1
        if m > 12:
            y, m = y + 1, 1


def tv_symbol(feed: str, day: date, raw: str | None = None) -> str:
    """TradingView symbol of the contract, e.g. CME_MINI:NQZ2026 (from NQZ6 or derived from the date)."""
    _, root, exch = PINE[feed]
    if raw and raw.startswith(root) and len(raw) >= len(root) + 2 and raw[len(root)] in "HMUZ":
        code, yd = raw[len(root)], raw[len(root) + 1:]
        if yd.isdigit():
            year = day.year - day.year % 10 + int(yd) if len(yd) == 1 else 2000 + int(yd[-2:])
            if year < day.year:
                year += 10
            return f"{exch}:{root}{code}{year}"
    code, year = front_contract(day)
    return f"{exch}:{root}{code}{year}"


def read_day(path: Path):
    ice, samples, contract = [], [], None
    olds, ends = [], []
    for line in path.read_text(encoding="ascii", errors="replace").splitlines():
        f = line.split(",")
        try:
            if f[0] == "I" and len(f) >= 8:
                ice.append((int(f[1]), f[2], float(f[3]), int(f[4]), int(f[5]), int(f[6]), int(f[7])))
            elif f[0] == "S" and len(f) >= 5 and f[3] and f[4]:
                samples.append((int(f[1]), (float(f[3]) + float(f[4])) / 2))
            elif f[0] == "C" and len(f) >= 3:
                contract = f[2]
            elif f[0] == "O" and len(f) >= 5:
                olds.append((int(f[1]), f[2], float(f[3]), int(f[4])))
            elif f[0] == "X" and len(f) >= 8:
                ends.append((int(f[1]), f[2], float(f[3]), int(f[4]), int(f[5]), int(f[6]), f[7]))
        except ValueError:
            continue
    return ice, samples, contract, olds, ends


def summarise(ice, samples, top: int):
    by = defaultdict(lambda: {"hidden": 0, "traded": 0, "n": 0, "first": 0, "last": 0})
    for ts, side, price, hidden, traded, _vis, _after in ice:
        a = by[(side, price)]
        a["hidden"] += hidden
        a["traded"] += traded
        a["n"] += 1
        a["first"] = a["first"] or ts
        a["last"] = ts
    last_mid = samples[-1][1] if samples else None
    out = []
    for (side, price), a in by.items():
        held = None
        if last_mid is not None:
            held = last_mid > price if side == "B" else last_mid < price
        out.append({"side": side, "price": price, "hidden": a["hidden"], "traded": a["traded"], "n": a["n"],
                    "first_utc": datetime.fromtimestamp(a["first"] / 1000, timezone.utc).strftime("%H:%M:%S"),
                    "last_utc": datetime.fromtimestamp(a["last"] / 1000, timezone.utc).strftime("%H:%M:%S"),
                    "held": held})
    out.sort(key=lambda x: -x["hidden"])
    return out[:top], last_mid, len(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="End-of-day iceberg report")
    ap.add_argument("--day", default=None, help="UTC day YYYY-MM-DD (default: latest day with data)")
    ap.add_argument("--mode", default="live", choices=["live", "replay"])
    ap.add_argument("--top", type=int, default=8, help="levels per market")
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args()

    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8-sig"))
    data_dir = Path(args.data_dir or cfg.get("data_dir") or HERE / "data")
    ev_dir = data_dir / "events" / args.mode
    day = args.day
    if day is None:
        days = sorted({p.stem for p in ev_dir.glob("*/*.csv")})
        if not days:
            print(f"no event logs in {ev_dir} - nothing to report (needs a live or replay run first)")
            return 0
        day = days[-1]
    d = date.fromisoformat(day)

    feeds = {}
    md = [f"# OrderflowDOM end-of-day report {day} ({args.mode})", "",
          "Iceberg fills: trade events that filled more than was visible. Prices are futures prices.",
          "\"held\" = at the end of the log the market stood on the right side of the price.", ""]
    for feed in PINE:
        path = ev_dir / feed / f"{day}.csv"
        if not path.exists():
            continue
        ice, samples, contract, olds, ends = read_day(path)
        levels, last_mid, n_levels = summarise(ice, samples, args.top)
        sym = tv_symbol(feed, d, contract)
        feeds[feed] = {"pine_market": PINE[feed][0], "contract": contract, "tv_symbol": sym,
                       "contract_derived": contract is None, "last_mid": last_mid,
                       "events": len(ice), "levels": levels}
        md += [f"## {feed}  ({sym}{', contract derived from the date' if contract is None else ''})", "",
               f"{len(ice)} iceberg fills at {n_levels} prices, last price {last_mid if last_mid is not None else 'n/a'}.", ""]
        if levels:
            md += ["| Side | Price | hidden | traded | fills | first (UTC) | last (UTC) | held |",
                   "|---|---|---|---|---|---|---|---|"]
            for lv in levels:
                md.append(f"| {'bid (buyer)' if lv['side'] == 'B' else 'ask (seller)'} | {lv['price']:.10g} | "
                          f"{lv['hidden']} | {lv['traded']} | {lv['n']} | {lv['first_utc']} | {lv['last_utc']} | "
                          f"{'yes' if lv['held'] else 'no' if lv['held'] is not None else 'n/a'} |")
            md.append("")
        utc = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%H:%M:%S")
        if ends:
            pulled = [e for e in ends if e[6] == "pulled"]
            md += [f"Large resting orders that ended: {len(ends) - len(pulled)} worked off, {len(pulled)} cancelled. "
                   "The largest cancelled ones:", "",
                   "| Time (UTC) | Side | Price | Size | traded | stood |", "|---|---|---|---|---|---|"]
            for e in sorted(pulled, key=lambda x: -x[3])[:6]:
                md.append(f"| {utc(e[0])} | {'bid' if e[1] == 'B' else 'ask'} | {e[2]:.10g} | {e[3]} | {e[4]} | {e[5]} s |")
            md.append("")
        if olds:
            buy = sum(o[3] for o in olds if o[1] == "B")
            sell = sum(o[3] for o in olds if o[1] == "A")
            md += [f"Old orders that triggered (stops or moved limit orders): {len(olds)} events, "
                   f"{buy} bought / {sell} sold. The largest:", "",
                   "| Time (UTC) | Direction | Price | Contracts |", "|---|---|---|---|"]
            for o in sorted(olds, key=lambda x: -x[3])[:6]:
                md.append(f"| {utc(o[0])} | {'buy' if o[1] == 'B' else 'sell'} | {o[2]:.10g} | {o[3]} |")
            md.append("")
        feeds[feed]["old_events"] = len(olds)
        feeds[feed]["walls_pulled"] = sum(1 for e in ends if e[6] == "pulled")
        feeds[feed]["walls_filled"] = sum(1 for e in ends if e[6] == "filled")
    if not feeds:
        print(f"no event log for {day} in {ev_dir} - nothing to report")
        return 0

    rep = data_dir / "reports"
    rep.mkdir(parents=True, exist_ok=True)
    (rep / f"{day}_eod.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    payload = {"asof": day, "mode": args.mode, "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
               "note": "prices are futures prices; side B = hidden buyer on the bid, A = hidden seller on the ask",
               "feeds": feeds}
    (rep / "ice_levels.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    for feed, f in feeds.items():
        held = sum(1 for lv in f["levels"] if lv["held"])
        print(f"{feed}: {f['events']} ICE fills, top {len(f['levels'])} levels ({held} held), {f['tv_symbol']}")
    print("report:", rep / f"{day}_eod.md")
    print("levels:", rep / "ice_levels.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
