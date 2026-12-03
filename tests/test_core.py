"""Unit tests: MBO book, trade aggregation, session reset, profile, bridge format."""
from __future__ import annotations

import time

import databento_dbn as dbn

from orderflow import PRICE_SCALE
from orderflow.book import OrderBook
from orderflow.bridge import render, write_atomic
from orderflow.feeds.databento_feed import _char
from orderflow.flow import NS, FlowStats, SessionClock
from orderflow.market import F_LAST, F_MAYBE_BAD_BOOK, F_SNAPSHOT, FeedConfig, Market

P = PRICE_SCALE


def px(x: float) -> int:
    return int(round(x * P))


def test_flag_constants_match_databento():
    assert F_LAST == dbn.F_LAST
    assert F_SNAPSHOT == dbn.F_SNAPSHOT
    assert F_MAYBE_BAD_BOOK == dbn.F_MAYBE_BAD_BOOK


def test_char_normalisation():
    assert _char("A") == "A"
    assert _char(66) == "B"

    class E:
        value = "T"
    assert _char(E()) == "T"


def test_book_add_cancel_modify():
    b = OrderBook()
    b.apply("A", "B", px(100), 5, 1)
    b.apply("A", "B", px(100), 3, 2)
    b.apply("A", "A", px(101), 4, 3)
    assert b.bids[px(100)] == 8 and b.order_count["B"][px(100)] == 2
    assert b.best_bid() == px(100) and b.best_ask() == px(101)
    b.apply("C", "B", px(100), 2, 1)          # partial cancel
    assert b.bids[px(100)] == 6 and b.order_count["B"][px(100)] == 2
    b.apply("C", "B", px(100), 3, 1)          # rest of order 1 (only 3 left)
    assert b.bids[px(100)] == 3 and b.order_count["B"][px(100)] == 1
    b.apply("M", "B", px(99.5), 7, 2)         # move order 2
    assert px(100) not in b.bids and b.bids[px(99.5)] == 7
    b.apply("T", "A", px(99.5), 7, 0)         # trades never touch the book
    assert b.bids[px(99.5)] == 7
    b.apply("R", "N", 0, 0, 0)
    assert not b.bids and not b.asks and not b.orders


def test_trade_merge_and_big_print():
    f = FlowStats(big_print=10, clock=SessionClock("Europe/Berlin", "00:00"))
    t = time.time_ns()
    f.on_trade(t, px(100), 6, "B", last_in_event=False)   # one sweep, two levels
    f.on_trade(t, px(100.25), 6, "B", last_in_event=False)
    f.end_event()
    f.on_trade(t + 1, px(100), 3, "A", last_in_event=True)
    assert len(f.tape) == 2
    sweep = f.tape[0]
    assert sweep.size == 12 and sweep.side == "B"
    assert sweep.price == (px(100) * 6 + px(100.25) * 6) // 12
    assert [p.size for p in f.big] == [12]
    assert f.cvd == 12 - 3 and f.volume == 15
    assert f.vap[px(100)] == [6, 3]
    assert f.delta_since(t + 1, 60) == 9


def test_session_reset():
    clock = SessionClock("Europe/Berlin", "09:00")
    f = FlowStats(big_print=100, clock=clock)
    # 08:59 and 09:01 Berlin on 2026-11-30 (UTC+1)
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Berlin")
    t1 = int(datetime(2026, 11, 30, 8, 59, tzinfo=tz).timestamp()) * NS
    t2 = int(datetime(2026, 11, 30, 9, 1, tzinfo=tz).timestamp()) * NS
    f.on_trade(t1, px(100), 5, "B")
    assert f.cvd == 5
    f.on_trade(t2, px(100), 2, "A")
    assert f.cvd == -2 and f.volume == 2


def test_profile_value_area():
    f = FlowStats(big_print=100, clock=SessionClock("Europe/Berlin", "00:00"))
    t = time.time_ns()
    for price, vol in [(99, 10), (100, 50), (101, 30), (102, 5), (98, 5)]:
        f.on_trade(t, px(price), vol, "B")
    poc, vah, val = f.profile()
    assert poc == px(100)
    # 70 % of 100 = 70: POC 50 + 101 (30) = 80 -> VA = 100..101
    assert (vah, val) == (px(101), px(100))


def test_market_snapshot_trades_ignored_and_walls():
    m = Market(FeedConfig(name="T", tick=0.25, wall_range_ticks=40, wall_mult=3.0))
    t = time.time_ns()
    oid = 1
    for i in range(1, 21):
        m.apply_mbo(t, "A", "B", px(100 - i * 0.25), 5, oid, 0); oid += 1
        m.apply_mbo(t, "A", "A", px(100 + i * 0.25), 5, oid, 0); oid += 1
    m.apply_mbo(t, "A", "B", px(98), 80, oid, F_LAST); oid += 1
    m.apply_mbo(t, "T", "B", px(100.25), 99, 0, F_SNAPSHOT | F_LAST)  # snapshot trade: ignored
    v = m.view(range_ticks=40)
    assert v.cvd == 0
    assert v.best_bid == 99.75 and v.best_ask == 100.25
    assert ("B", 98.0, 85) in v.walls
    assert v.bids[round(98 / 0.25)] == 85


def test_bridge_render_and_atomic_write(tmp_path):
    m = Market(FeedConfig(name="NQ", tick=0.25, big_print=5))
    t = time.time_ns()
    m.apply_mbo(t, "A", "B", px(21000), 4, 1, 0)
    m.apply_mbo(t, "A", "A", px(21000.25), 6, 2, F_LAST)
    m.apply_mbo(t, "T", "B", px(21000.25), 6, 0, 0)
    m.apply_mbo(t, "C", "A", px(21000.25), 6, 2, F_LAST)
    text = render(m.view())
    lines = text.splitlines()
    assert lines[0].startswith("H,2,NQ,")
    assert lines[1] == "Q,21000.25,21000,,4,0"
    assert lines[2].startswith("D,6,6,6,6")
    assert any(l.startswith("P,") and l.endswith(",21000.25,6,B") for l in lines)
    target = tmp_path / "NQ.txt"
    assert write_atomic(target, text)
    assert target.read_text() == text


def test_iceberg_fill_detected():
    m = Market(FeedConfig(name="NQ", tick=0.25, ice_min=10))
    t = time.time_ns()
    m.apply_mbo(t, "A", "B", px(100), 3, 1, 0)           # 3 visible on the bid
    m.apply_mbo(t, "A", "A", px(100.25), 2, 2, F_LAST)
    # seller hits the bid for 15 although only 3 show: 12 hidden
    m.apply_mbo(t + 1, "T", "A", px(100), 15, 0, 0)
    m.apply_mbo(t + 1, "C", "B", px(100), 3, 1, 0)
    m.apply_mbo(t + 1, "A", "B", px(100), 3, 9, F_LAST)  # refill shows again
    # small overfill (9 hidden) stays below the threshold
    m.apply_mbo(t + 2, "T", "B", px(100.25), 11, 0, F_LAST)
    v = m.view()
    assert len(v.ice) == 1
    i = v.ice[0]
    assert (i.side, i.price, i.hidden, i.traded, i.visible, i.after) == ("B", px(100), 12, 15, 3, 3)
    assert v.ice_at == {("B", round(100 / 0.25)): 12}
    assert "I," in render(v) and render(v).splitlines()[-1].endswith(",B,100,12,15")


def test_iceberg_snapshot_trades_ignored():
    m = Market(FeedConfig(name="NQ", tick=0.25, ice_min=10))
    t = time.time_ns()
    m.apply_mbo(t, "T", "A", px(100), 50, 0, F_SNAPSHOT | F_LAST)
    assert m.view().ice == []


def test_event_log_rows(tmp_path):
    from orderflow.eventlog import EventLog
    m = Market(FeedConfig(name="NQ", tick=0.25, big_print=5, ice_min=10))
    t = time.time_ns()
    m.apply_mbo(t, "A", "B", px(100), 3, 1, 0)
    m.apply_mbo(t, "A", "A", px(100.25), 2, 2, F_LAST)
    m.apply_mbo(t + 1, "T", "A", px(100), 15, 0, F_LAST)      # big print and iceberg at once
    ev = EventLog([m], tmp_path, "replay")
    rows = ev.collect(m)
    kinds = [r.split(",")[0] for r in rows]
    assert kinds == ["P", "I", "S"]
    assert rows[0].endswith(",100,15,A")
    assert rows[1].endswith(",B,100,12,15,3,3")
    assert rows[2].split(",")[3:10] == ["100", "100.25", "3", "2", "100", "-15", "15"]
    assert ev.collect(m) == []                                 # nothing new: nothing written
    ev._write(m, rows)
    files = list((tmp_path / "replay" / "NQ").glob("*.csv"))
    assert len(files) == 1 and files[0].read_text().count("\n") == 3


def test_rotation_and_recording_cleanup(tmp_path):
    from orderflow.feeds.databento_feed import DatabentoFeed
    m = Market(FeedConfig(name="NQ", dataset="GLBX.MDP3", symbol="NQ.v.0"))
    assert DatabentoFeed("GLBX.MDP3", [m])._seconds_to_rotation() is None      # no recording: no rotation
    f = DatabentoFeed("GLBX.MDP3", [m], record_dir=tmp_path, rotate_utc="22:05")
    assert 30 < f._seconds_to_rotation() <= 86400 + 30
    # a connection that never delivered data must not leave an empty file behind
    f._rec_path = tmp_path / "empty.dbn.zst"
    f._rec_file = open(f._rec_path, "wb")
    f._close_recording()
    assert not (tmp_path / "empty.dbn.zst").exists()


def test_lag_only_for_live_records():
    m = Market(FeedConfig(name="NQ", tick=0.25))
    now = time.time_ns()
    m.apply_mbo(now - 50_000_000, "A", "B", px(100), 1, 1, F_LAST)   # status WAIT: no lag
    assert m.view().lag_ms is None
    m.set_status("LIVE")
    m.apply_mbo(now - 3_600 * NS, "A", "B", px(99), 1, 2, F_SNAPSHOT | F_LAST)   # snapshot: ignored
    assert m.lag_ms is None
    m.apply_mbo(time.time_ns() - 50_000_000, "A", "B", px(98), 1, 3, F_LAST)
    assert 45 <= m.view().lag_ms <= 500
    assert "T," in render(m.view())


def test_bars_delta_poc_and_events():
    from orderflow.bars import BarSeries, ladder_step_ticks
    s = BarSeries(300)
    t0 = 1_795_618_800 * NS                       # 2026-11-25 14:20:00 UTC, a 5 minute boundary
    assert t0 % (300 * NS) == 0
    s.on_trade(t0 + 1 * NS, px(100), 5, "B")
    s.on_trade(t0 + 2 * NS, px(101), 3, "A")
    s.on_trade(t0 + 3 * NS, px(101), 4, "A")
    s.on_big()
    s.on_ice(12)
    s.on_trade(t0 + 299 * NS, px(102), 1, "B")    # still the first bar
    s.on_trade(t0 + 300 * NS, px(103), 2, "B")    # next bar starts exactly on the boundary
    a, b = s.snapshot()
    assert (a.start_ns, a.done, b.start_ns, b.done) == (t0, True, t0 + 300 * NS, False)
    assert (a.open, a.high, a.low, a.close) == (px(100), px(102), px(100), px(102))
    assert (a.buy, a.sell, a.volume, a.delta) == (6, 7, 13, -1)
    assert a.poc == px(101) and (a.big, a.ice, a.hidden) == (1, 1, 12)
    assert a.diverges                               # closed up on net selling
    assert b.poc == px(103) and not b.diverges
    # ladder row: a typical bar should span about ten rows
    assert ladder_step_ticks([a, b], px(0.25), fallback=8) == 8          # too few finished bars
    bars = [a, a, a]                                # range 2.0 = 8 ticks -> 1 tick rows
    assert ladder_step_ticks(bars, px(0.25), fallback=8) == 1
    wide = [type(a)(0, px(100), px(150), px(100), px(150), done=True)] * 3   # 50 points = 200 ticks
    assert ladder_step_ticks(wide, px(0.25), fallback=8) == 20           # 5 point rows


def test_market_feeds_bars_and_event_log(tmp_path):
    from orderflow.eventlog import EventLog
    m = Market(FeedConfig(name="NQ", tick=0.25, big_print=5, ice_min=10))
    t0 = 1_795_618_800 * NS
    m.apply_mbo(t0, "A", "B", px(100), 3, 1, 0)
    m.apply_mbo(t0, "A", "A", px(100.25), 2, 2, F_LAST)
    m.apply_mbo(t0 + NS, "T", "A", px(100), 15, 0, F_LAST)        # big print + iceberg in bar 1
    m.apply_mbo(t0 + 301 * NS, "T", "B", px(100.25), 1, 0, F_LAST)  # opens bar 2 (and the 15 min bar goes on)
    v = m.view()
    five, fifteen = v.bars[300], v.bars[900]
    assert len(five) == 2 and len(fifteen) == 1
    assert (five[0].sell, five[0].big, five[0].ice, five[0].hidden, five[0].done) == (15, 1, 1, 12, True)
    assert fifteen[0].volume == 16 and not fifteen[0].done
    rows = EventLog([m], tmp_path, "replay").collect(m)
    bar_rows = [r for r in rows if r.startswith("B,")]
    assert len(bar_rows) == 1 and bar_rows[0].startswith(f"B,300,{t0 // 1_000_000},100,100,100,100,0,15,15,100,1,1,12")


def test_snapshot_trades_do_not_make_bars():
    m = Market(FeedConfig(name="NQ", tick=0.25))
    m.apply_mbo(time.time_ns(), "T", "A", px(100), 50, 0, F_SNAPSHOT | F_LAST)
    assert m.view().bars[300] == []


def test_old_orders_are_flagged():
    m = Market(FeedConfig(name="YM", tick=1.0, old_id_gap=1000, old_min=5))
    t0 = 1_795_618_800 * NS
    m.apply_mbo(t0, "A", "B", px(100), 5, 5_000_000, 0)               # newest order id in the book
    m.apply_mbo(t0, "A", "A", px(101), 5, 5_000_001, F_LAST)
    m.apply_mbo(t0 + NS, "T", "B", px(101), 3, 5_000_002, F_LAST)     # fresh market order: not old
    assert m.view().olds == []
    m.apply_mbo(t0 + 2 * NS, "T", "A", px(100), 4, 4_000_000, 0)      # id far behind: placed long ago
    m.apply_mbo(t0 + 2 * NS, "T", "A", px(99), 3, 4_000_001, F_LAST)  # same event, summed
    m.apply_mbo(t0 + 3 * NS, "T", "A", px(99), 2, 4_000_002, F_LAST)  # below old_min: counted in the bar only
    m.apply_mbo(t0 + 4 * NS, "T", "A", px(99), 9, 0, F_LAST)          # no order id: ignored
    v = m.view()
    assert [(o.side, o.price, o.size) for o in v.olds] == [("A", px(99), 7)]
    assert (v.bars[300][0].old_sell, v.bars[300][0].old_buy) == (9, 0)


def test_large_order_age_filled_and_pulled():
    m = Market(FeedConfig(name="T", tick=0.25, wall_range_ticks=40, wall_mult=3.0, wall_min_age_s=10))
    t0 = 1_795_618_800 * NS
    oid = 1
    for i in range(1, 21):
        m.apply_mbo(t0, "A", "B", px(100 - i * 0.25), 5, oid, 0); oid += 1
        m.apply_mbo(t0, "A", "A", px(100 + i * 0.25), 5, oid, 0); oid += 1
    m.apply_mbo(t0, "A", "B", px(98), 80, 900, 0)        # big bid
    m.apply_mbo(t0, "A", "A", px(102), 60, 901, F_LAST)  # big ask
    m.view()                                              # first sight: both start to age
    m.apply_mbo(t0 + 30 * NS, "T", "A", px(98), 50, 0, 0)       # 50 trade into the bid ...
    m.apply_mbo(t0 + 30 * NS, "C", "B", px(98), 50, 900, F_LAST)
    v = m.view(range_ticks=40)
    key = ("B", round(98 / 0.25))
    assert v.wall_info[key] == (30.0, 50)                 # 30 s old, 50 filled, 35 still resting
    m.apply_mbo(t0 + 40 * NS, "T", "A", px(98), 30, 0, 0)
    m.apply_mbo(t0 + 40 * NS, "C", "B", px(98), 30, 900, 0)     # ... worked off
    m.apply_mbo(t0 + 40 * NS, "C", "A", px(102), 60, 901, F_LAST)   # and the ask is cancelled untouched
    v = m.view(range_ticks=40)
    ends = {(e.side, e.kind): (e.size, e.filled, e.age_s) for e in v.wall_ends}
    assert ends == {("B", "filled"): (85, 80, 40.0), ("A", "pulled"): (65, 0, 40.0)}
    # a large order that disappears within seconds is noise, not an event
    m.apply_mbo(t0 + 50 * NS, "A", "A", px(103), 70, 902, F_LAST)
    m.view()
    m.apply_mbo(t0 + 53 * NS, "C", "A", px(103), 70, 902, F_LAST)
    assert len(m.view().wall_ends) == 2
