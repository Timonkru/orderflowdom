# What was measured

Everything here was produced by the scripts in `tools/` on real exchange data
(Databento, CME Globex and Eurex). The data itself is licensed and not part of
this repository. Sample sizes are small: read the numbers as checks, not as
market laws.

## 1. Is the order book right?

`tools/replay_check.py` rebuilds the book from market-by-order data, starting
at the full-book snapshot at UTC midnight, and compares it with the exchange
book the data vendor publishes (`mbp-10`).

| Market, window (UTC), 2026-11-25 | Top of book | 10 levels with size and order count | Volume | Buy minus sell |
|---|---|---|---|---|
| NQ, 00:00–02:00 | 247,786 checks, 0 mismatches | 24,797 checks, 0 | 26,132 = 26,132 | −702 = −702 |
| NQ, 14:30–15:00 (US open) | 394,957 checks, 0 | 39,465 checks, 0 | 131,303 = 131,303 | −1,021 = −1,021 |
| YM, 14:30–15:00 (US open) | 80,584 checks, 0 | 8,151 checks, 0 | 13,289 = 13,289 | +971 = +971 |
| FDAX, 08:00–08:30 (cash open) | 16,345 checks, 0 | 1,633 checks, 0 | 2,505 = 2,505 | −283 = −283 |

One day per market. Other days, the Eurex closing auction and contract rolls
are not covered.

## 2. How rare are icebergs?

`tools/iceberg_probe.py`, NQ, 2026-11-25, 00:00–15:45 UTC. An iceberg fill is
a trade event that fills more than was visible at that price.

| Session | Volume | Fills beyond visible size | 10 or more hidden | New order within 50 ms after a fill | Same after a plain cancel |
|---|---|---|---|---|---|
| Asia | 106,641 | 0.06 % of traded levels | 0 | 28 % | 41 % |
| Europe | 117,960 | 0.41 % | 9 | 28.5 % | 42 % |
| US (75 min) | 282,079 | 0.11 % | 7 | 57 % | 47 % |

- Clear icebergs are rare: 16 in the day at the default threshold.
- "Refill after a fill" is no cleaner than the base rate of quotes being
  replaced, except slightly in the US session, where market making explains it
  just as well. It is not shown.
- The naive absorption ratio (volume at a price divided by the largest visible
  size there) has a median of 13 to 18 on active prices. A marker built on it
  would fire everywhere.

## 3. What happens to large resting orders?

YM, 2026-11-25, whole day: 1,315 large resting levels ended; **94 % were
cancelled, 6 % were worked off by trades**. Median size 18 contracts. Resting
size is mostly not traded, which is why the end of a level is shown and
logged but never announced.

## 4. Old orders (triggered stops)

Trade records carry the aggressor's order id. Normally it is brand new; when
it is far behind the newest id in the book, the order was placed long before
it traded: a triggered stop, or a resting limit moved to a marketable price
(the two cannot be told apart). YM, same day: 0.4 % of the volume, 8 events of
five or more contracts, present in 39 of 188 five-minute bars.

## 5. Does bar delta sort breakout trades? No.

Pre-registered before the data was bought: hypotheses, features, benchmarks
and the discovery / holdout split were written down first.

- 1,862 backtested breakout trades on the Dow (eight intraday setups,
  trailing-stop exit, first break per setup and day), June 2025 to June 2026.
- Delta from 17.1 million YM trades. Feature: delta divided by volume over the
  five minutes that end one minute before the entry, signed by trade
  direction. No value from the trigger minute.
- Comparison: trades with the delta in trade direction versus against it.

| Test | Discovery (170 days, 1,210 trades) | Holdout (89 days, 652 trades) |
|---|---|---|
| All setups, 5 min delta with vs against | −0.014 R, t −0.20 | −0.031 R, t −0.32 |
| 15 min delta | t −0.77 | t −1.01 |
| Delta of the reference candle | t −0.35 | t +0.52 |
| Rank correlation delta to result | −0.025 | −0.057 |

The random control (delta of another day at the same clock time) gives
differences of the same size. Delta and price point the same way in about
70 % of the cases: on these timeframes the delta mostly repeats what the
candle already shows.

**Verdict:** on this market and year the bar delta carries no usable
information for breakout entries. The "volume with / against the move" line
is a display, not a filter.

Not tested: iceberg levels, large resting orders and old orders as support
or resistance. They need full order book history, and with events this rare a
year of data would be the minimum.

## Limits

One market and one year for the trade test, one day per market for the book
checks. Thresholds (`big_print`, `ice_min`, `old_id_gap`, wall multiple) are
starting values and have not been tuned or validated.
