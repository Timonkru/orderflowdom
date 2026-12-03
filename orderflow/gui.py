"""DOM window: price ladder, bar table or time and sales, cumulative delta.

Three views, chosen at the top:
  5 min / 15 min   for chart traders: a coarse ladder (row height follows the
                   typical bar range) and one line of order flow per bar
  Tick             the raw ladder and the full tape

Pure painting widgets (no table models) so a full redraw stays cheap. The
window only reads MarketView copies; it never touches the feed.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from PySide6.QtCore import QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QHBoxLayout, QLabel, QMainWindow,
                               QSizePolicy, QSplitter, QStackedWidget, QVBoxLayout, QWidget)

from .bars import ladder_step_ticks
from .bridge import default_dir
from .market import Market, MarketView

TZ = ZoneInfo("Europe/Berlin")

BG = QColor("#111317")
ROW_ALT = QColor("#15181d")
GRID = QColor("#22262d")
TEXT = QColor("#c8cdd5")
DIM = QColor("#6c737e")
BID = QColor("#2e8b62")
ASK = QColor("#b4454f")
BUY_VOL = QColor(46, 139, 98, 110)
SELL_VOL = QColor(180, 69, 79, 110)
GOLD = QColor("#e2b54a")
ICE = QColor("#4fb3d9")
LAST_ROW = QColor("#2a2f38")

STATUS_COLOR = {"LIVE": "#2e8b62", "SIM": "#e2b54a", "REPLAY": "#4fb3d9", "QUIET": "#c0893a",
                "WAIT": "#6c737e", "STALE": "#b4454f", "ERROR": "#b4454f"}

# view name -> (bar seconds or 0 for the tick view, refresh ms, ladder row in ticks before bars exist)
MODES = {"5 min": (300, 500, 8), "15 min": (900, 500, 16), "Tick": (0, 100, 1)}


def tick_decimals(tick: float) -> int:
    s = f"{tick:.10f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def fmt_price(p: float, tick: float) -> str:
    return f"{p:,.{tick_decimals(tick)}f}".replace(",", " ")


def fmt_signed(x: int) -> str:
    return f"{x:+,}".replace(",", ".")


def fmt_int(x: int) -> str:
    return f"{x:,}".replace(",", ".")


def fmt_age(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02d}"


class Ladder(QWidget):
    COLS = ("SOLD", "BID", "PRICE", "ASK", "BOUGHT")

    def __init__(self) -> None:
        super().__init__()
        self.view: MarketView | None = None
        self.center: float | None = None
        self.manual_until = 0.0
        self.step = 1                      # ticks per row (1 = raw ladder)
        self.font = QFont("Consolas", 10)
        self.bold = QFont("Consolas", 10, QFont.Weight.Bold)
        self.row_h = QFontMetrics(self.font).height() + 3
        self.setMinimumWidth(330)

    def rows(self) -> int:
        return max(1, self.height() // self.row_h - 1)

    def set_step(self, step: int) -> None:
        if step != self.step:
            self.step = max(1, step)
            self.center = None             # new grid: centre on the market again

    def set_view(self, v: MarketView) -> None:
        self.view = v
        mid = v.mid
        if mid is not None:
            if self.center is None:
                self.center = mid
            elif time.time() > self.manual_until:
                if abs(mid - self.center) > self.rows() * 0.3 * v.tick * self.step:
                    self.center = mid
        self.update()

    def wheelEvent(self, ev) -> None:
        if self.view is None or self.center is None:
            return
        steps = ev.angleDelta().y() / 120
        self.center += steps * 3 * self.view.tick * self.step
        self.manual_until = time.time() + 15
        self.update()

    def mouseDoubleClickEvent(self, ev) -> None:
        self.manual_until = 0
        if self.view is not None:
            self.center = self.view.mid
        self.update()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        v = self.view
        w, h = self.width(), self.height()
        widths = [0.19, 0.19, 0.24, 0.19, 0.19]
        xs = [0]
        for f in widths:
            xs.append(xs[-1] + f * w)
        p.setFont(self.bold)
        p.setPen(DIM)
        for i, name in enumerate(self.COLS):
            p.drawText(QRectF(xs[i], 0, xs[i + 1] - xs[i], self.row_h), Qt.AlignmentFlag.AlignCenter, name)
        if v is None or self.center is None:
            p.setPen(DIM)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "waiting for data")
            return
        tick, st = v.tick, self.step
        row_price = tick * st                       # price height of one row

        def row_of(price: float) -> int:
            return round(price / tick) // st

        # sum the tick levels into rows
        bids: dict[int, int] = {}
        asks: dict[int, int] = {}
        vap: dict[int, list[int]] = {}
        for k, s in v.bids.items():
            bids[k // st] = bids.get(k // st, 0) + s
        for k, s in v.asks.items():
            asks[k // st] = asks.get(k // st, 0) + s
        for k, (b, s) in v.vap.items():
            a = vap.setdefault(k // st, [0, 0])
            a[0] += b
            a[1] += s
        ice: dict[tuple[str, int], int] = {}
        for (side, k), hid in v.ice_at.items():
            ice[(side, k // st)] = ice.get((side, k // st), 0) + hid
        walls = {row_of(price): side for side, price, _ in v.walls}
        # large resting orders: how long they stand and how much traded against them (oldest per row)
        notes: dict[tuple[str, int], str] = {}
        for (side, k), (age, filled) in sorted(v.wall_info.items(), key=lambda kv: kv[1][0]):
            notes[(side, k // st)] = fmt_age(age) + (f" f{filled}" if filled else "")
        # ... and the ones that ended in the last 30 seconds
        ended: dict[tuple[str, int], tuple[str, bool]] = {}
        for e in v.wall_ends:
            if v.ts_ns - e.ts_ns <= 30 * 1_000_000_000:
                ended[(e.side, round(e.price / 1e9 / tick) // st)] = (f"{e.kind} {e.size}", e.kind == "pulled")
        poc_row = row_of(v.profile[0]) if v.profile else None
        last_row = row_of(v.last) if v.last is not None else None
        bb_row = row_of(v.best_bid) if v.best_bid is not None else None
        ba_row = row_of(v.best_ask) if v.best_ask is not None else None

        rows = self.rows()
        top_key = round(self.center / row_price) + rows // 2
        shown = range(top_key - rows + 1, top_key + 1)
        max_book = max([bids.get(k, 0) for k in shown] + [asks.get(k, 0) for k in shown] + [1])
        max_vol = max([max(vap[k]) for k in shown if k in vap] or [1])
        label_tick = row_price if row_price >= 1 else tick
        p.setFont(self.font)
        for r in range(rows):
            key = top_key - r
            y = (r + 1) * self.row_h
            p.fillRect(QRectF(0, y, w, self.row_h), ROW_ALT if r % 2 else BG)
            if last_row == key:
                p.fillRect(QRectF(xs[2], y, xs[3] - xs[2], self.row_h), LAST_ROW)
            bid = bids.get(key, 0)
            ask = asks.get(key, 0)
            bought, sold = vap.get(key, (0, 0))
            self._bar(p, xs[0], y, xs[1] - xs[0], sold / max_vol, SELL_VOL, True)
            self._bar(p, xs[4], y, xs[5] - xs[4], bought / max_vol, BUY_VOL, False)
            if bid:
                self._bar(p, xs[1], y, xs[2] - xs[1], bid / max_book, BID.darker(170), True)
            if ask:
                self._bar(p, xs[3], y, xs[4] - xs[3], ask / max_book, ASK.darker(170), False)
            wall = walls.get(key)
            p.setFont(self.bold)
            p.setPen(ICE)
            ice_b = ice.get(("B", key))
            ice_a = ice.get(("A", key))
            if ice_b:     # bid values are right aligned, so the mark goes left
                p.drawText(QRectF(xs[1] + 4, y, xs[2] - xs[1] - 8, self.row_h),
                           Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, f"ICE {ice_b}")
            if ice_a:     # ask values are left aligned, so the mark goes right
                p.drawText(QRectF(xs[3] + 4, y, xs[4] - xs[3] - 8, self.row_h),
                           Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, f"ICE {ice_a}")
            for col, side, x0, x1, ice_here, align in (
                    (1, "B", xs[1], xs[2], ice_b, Qt.AlignmentFlag.AlignLeft),
                    (3, "A", xs[3], xs[4], ice_a, Qt.AlignmentFlag.AlignRight)):
                if ice_here:
                    continue                      # the iceberg mark has the spot
                txt, colr = "", GOLD
                if (side, key) in ended:
                    txt, pulled = ended[(side, key)]
                    colr = ASK if pulled else DIM
                elif (side, key) in notes:
                    txt = notes[(side, key)]
                if txt:
                    p.setFont(self.font)
                    p.setPen(colr)
                    p.drawText(QRectF(x0 + 4, y, x1 - x0 - 8, self.row_h), Qt.AlignmentFlag.AlignVCenter | align, txt)
            for i, val in ((0, sold), (1, bid), (3, ask), (4, bought)):
                if val:
                    is_wall = (i == 1 and wall == "B") or (i == 3 and wall == "A")
                    p.setFont(self.bold if is_wall else self.font)
                    p.setPen(GOLD if is_wall else TEXT)
                    p.drawText(QRectF(xs[i] + 4, y, xs[i + 1] - xs[i] - 8, self.row_h),
                               Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignRight if i < 2 else Qt.AlignmentFlag.AlignLeft),
                               fmt_int(val))
            is_poc = poc_row == key
            p.setFont(self.bold if is_poc else self.font)
            p.setPen(BID if bb_row == key else ASK if ba_row == key else TEXT)
            label = fmt_price(key * row_price, label_tick) + ("  POC" if is_poc else "")
            p.drawText(QRectF(xs[2], y, xs[3] - xs[2], self.row_h), Qt.AlignmentFlag.AlignCenter, label)
        p.setPen(QPen(GRID))
        for x in xs[1:-1]:
            p.drawLine(int(x), self.row_h, int(x), h)

    def _bar(self, p: QPainter, x: float, y: float, width: float, frac: float, color: QColor, right: bool) -> None:
        if frac <= 0:
            return
        bw = max(1.0, min(1.0, frac) * (width - 4))
        bx = x + width - 2 - bw if right else x + 2
        p.fillRect(QRectF(bx, y + 2, bw, self.row_h - 4), color)


class Tape(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.view: MarketView | None = None
        self.font = QFont("Consolas", 10)
        self.bold = QFont("Consolas", 10, QFont.Weight.Bold)
        self.row_h = QFontMetrics(self.font).height() + 2
        self.setMinimumWidth(0)       # the splitter can fold the tape away

    def set_view(self, v: MarketView) -> None:
        self.view = v
        self.update()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        v = self.view
        p.setFont(self.bold)
        p.setPen(DIM)
        p.drawText(QRectF(6, 0, self.width(), self.row_h), Qt.AlignmentFlag.AlignVCenter, "TIME           PRICE      SIZE")
        if v is None:
            return
        rows = self.height() // self.row_h - 1
        for i, pr in enumerate(reversed(v.tape[-rows:])):
            y = (i + 1) * self.row_h
            t = datetime.fromtimestamp(pr.ts_ns / 1e9, TZ).strftime("%H:%M:%S.%f")[:-3]
            big = pr.size >= self._big_threshold(v)
            col = BID if pr.side == "B" else ASK if pr.side == "A" else DIM
            if big:
                p.fillRect(QRectF(0, y, self.width(), self.row_h), QColor(col.red(), col.green(), col.blue(), 55))
            p.setFont(self.bold if big else self.font)
            p.setPen(GOLD if big else col)
            p.drawText(QRectF(6, y, self.width() - 12, self.row_h), Qt.AlignmentFlag.AlignVCenter,
                       f"{t}  {fmt_price(pr.price / 1e9, v.tick):>10}  {pr.size:>5}")

    @staticmethod
    def _big_threshold(v: MarketView) -> int:
        return min((b.size for b in v.big), default=10 ** 9)


class BarTable(QWidget):
    """One line of order flow per bar, newest on top; the first line is the running bar."""
    COLS = (("TIME", 0.09), ("CLOSE", 0.15), ("MOVE", 0.11), ("DELTA", 0.18), ("VOLUME", 0.11), ("MOST AT", 0.14), ("EVENTS", 0.22))

    def __init__(self) -> None:
        super().__init__()
        self.view: MarketView | None = None
        self.seconds = 300
        self.font = QFont("Consolas", 10)
        self.bold = QFont("Consolas", 10, QFont.Weight.Bold)
        self.row_h = QFontMetrics(self.font).height() + 5
        self.setMinimumWidth(0)

    def set_view(self, v: MarketView, seconds: int) -> None:
        self.view, self.seconds = v, seconds
        self.update()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        w = self.width()
        xs = [6.0]
        for _, f in self.COLS:
            xs.append(xs[-1] + f * (w - 12))
        right = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight
        p.setFont(self.bold)
        p.setPen(DIM)
        for i, (name, _) in enumerate(self.COLS):
            p.drawText(QRectF(xs[i], 0, xs[i + 1] - xs[i] - 6, self.row_h), right, name)
        v = self.view
        if v is None:
            return
        bars = list(reversed(v.bars.get(self.seconds, [])))
        if not bars:
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "no trades yet")
            return
        rows = max(1, self.height() // self.row_h - 2)
        bars = bars[:rows]
        max_delta = max([abs(b.delta) for b in bars] + [1])
        dec = tick_decimals(v.tick)
        for i, b in enumerate(bars):
            y = (i + 1) * self.row_h
            if i % 2:
                p.fillRect(QRectF(0, y, w, self.row_h), ROW_ALT)
            move = (b.close - b.open) / 1e9
            col = BID if b.delta > 0 else ASK if b.delta < 0 else DIM
            flag = b.diverges and b.done
            frac = abs(b.delta) / max_delta       # delta bar behind the number
            p.fillRect(QRectF(xs[3] + 4, y + 3, frac * (xs[4] - xs[3] - 10), self.row_h - 6),
                       QColor(col.red(), col.green(), col.blue(), 90))
            p.setFont(self.font if b.done else self.bold)
            t = datetime.fromtimestamp(b.start_ns / 1e9, TZ).strftime("%H:%M")
            cells = [(t if b.done else t + "*", DIM if b.done else TEXT),
                     (fmt_price(b.close / 1e9, v.tick), TEXT),
                     (f"{move:+.{dec}f}", BID if move > 0 else ASK if move < 0 else DIM),
                     (fmt_signed(b.delta) + (" !" if flag else ""), GOLD if flag else col),
                     (fmt_int(b.volume), TEXT),
                     (fmt_price(b.poc / 1e9, v.tick) if b.poc else "", DIM)]
            for j, (txt, c) in enumerate(cells):
                p.setPen(c)
                p.drawText(QRectF(xs[j], y, xs[j + 1] - xs[j] - 6, self.row_h), right, txt)
            marks = []
            if b.ice:
                marks.append((f"ICE+{b.hidden}", ICE))
            if b.big:
                marks.append((f"{b.big}big", GOLD))
            if b.old_buy:
                marks.append((f"oB{b.old_buy}", BID))
            if b.old_sell:
                marks.append((f"oS{b.old_sell}", ASK))
            x = xs[7] - 6
            p.setFont(self.bold)
            for txt, c in reversed(marks):
                tw = p.fontMetrics().horizontalAdvance(txt)
                p.setPen(c)
                p.drawText(QRectF(x - tw, y, tw, self.row_h), right, txt)
                x -= tw + 6
        p.setFont(self.font)
        p.setPen(DIM)
        p.drawText(QRectF(6, self.height() - self.row_h, w - 12, self.row_h), Qt.AlignmentFlag.AlignVCenter,
                   "* running bar   ! closed against its delta   oB / oS = old orders triggered (stops), bought / sold")


class CvdChart(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.view: MarketView | None = None
        self.font = QFont("Consolas", 9)
        self.setMinimumHeight(140)

    def set_view(self, v: MarketView) -> None:
        self.view = v
        self.update()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), BG)
        p.setFont(self.font)
        p.setPen(DIM)
        p.drawText(6, 14, "CUMULATIVE DELTA (session, last 30 min)")
        v = self.view
        if v is None or len(v.cvd_series) < 2:
            return
        pts = v.cvd_series
        lo = min(c for _, c in pts)
        hi = max(c for _, c in pts)
        lo, hi = min(lo, 0), max(hi, 0)
        if hi == lo:
            hi += 1
        w, h = self.width() - 70, self.height() - 26
        t0, t1 = pts[0][0], max(pts[-1][0], pts[0][0] + 1)

        def xy(t: int, c: int) -> tuple[float, float]:
            return 6 + (t - t0) / (t1 - t0) * w, 20 + (hi - c) / (hi - lo) * h

        p.setPen(QPen(GRID, 1, Qt.PenStyle.DashLine))
        _, y0 = xy(t0, 0)
        p.drawLine(6, int(y0), 6 + w, int(y0))
        col = BID if pts[-1][1] >= 0 else ASK
        p.setPen(QPen(col, 1.6))
        prev = xy(*pts[0])
        for t, c in pts[1:]:
            cur = xy(t, c)
            p.drawLine(int(prev[0]), int(prev[1]), int(cur[0]), int(cur[1]))
            prev = cur
        p.setPen(col)
        p.drawText(int(prev[0]) + 6, int(prev[1]) + 4, fmt_signed(pts[-1][1]))


class MainWindow(QMainWindow):
    def __init__(self, markets: list[Market], bound: bool = False) -> None:
        """bound=True: the window belongs to its one market for good (no market switch, own saved layout)."""
        super().__init__()
        self.markets = {m.cfg.name: m for m in markets}
        self.bound = bound and len(markets) == 1
        self.setWindowTitle("OrderflowDOM " + markets[0].cfg.name if self.bound else "OrderflowDOM")
        self.resize(980, 900)
        root = QWidget()
        lay = QVBoxLayout(root)
        lay.setContentsMargins(6, 6, 6, 6)
        top = QHBoxLayout()
        self.pick = QComboBox()
        self.pick.addItems(list(self.markets))
        self.mode = QComboBox()
        self.mode.addItems(list(MODES))
        self.mode.setToolTip("5 min / 15 min: coarse ladder and one line per bar. Tick: raw ladder and full tape.")
        self.on_top = QCheckBox("On top")
        self.on_top.setToolTip("Keep this window above all others (e.g. next to the MT5 charts)")
        self.sound = QCheckBox("Sound")
        self.sound.setToolTip("Short system sound on a new iceberg fill or big print")
        self.follow = QCheckBox("Follow MT5")
        self.follow.setToolTip("Switch market and 5 min / 15 min view to the MT5 chart you opened or clicked last")
        self.status = QLabel()
        self.stats = QLabel()
        self.event_line = QLabel()
        for lbl in (self.status, self.stats, self.event_line):
            lbl.setFont(QFont("Consolas", 10))
            lbl.setMinimumWidth(0)       # long header text must not force a wide window
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.name = QLabel(markets[0].cfg.name)
        self.name.setFont(QFont("Consolas", 11, QFont.Weight.Bold))
        top.addWidget(self.name)
        top.addWidget(self.pick)
        self.pick.setVisible(not self.bound)
        self.name.setVisible(self.bound)
        top.addWidget(self.mode)
        top.addWidget(self.on_top)
        top.addWidget(self.sound)
        top.addWidget(self.follow)
        top.addWidget(self.status, 2)
        top.addWidget(self.stats, 3)
        lay.addLayout(top)
        lay.addWidget(self.event_line)
        split = QSplitter(Qt.Orientation.Horizontal)
        self.ladder = Ladder()
        right = QSplitter(Qt.Orientation.Vertical)
        self.tape = Tape()
        self.bar_table = BarTable()
        self.stack = QStackedWidget()
        self.stack.setMinimumWidth(0)
        self.stack.addWidget(self.bar_table)
        self.stack.addWidget(self.tape)
        self.cvd = CvdChart()
        right.addWidget(self.stack)
        right.addWidget(self.cvd)
        right.setSizes([620, 200])
        split.addWidget(self.ladder)
        split.addWidget(right)
        split.setSizes([470, 510])
        lay.addWidget(split, 1)
        self.setCentralWidget(root)
        self.setStyleSheet("QWidget{background:#111317;color:#c8cdd5;} QComboBox{padding:3px 8px;border:1px solid #2a2f38;} "
                           "QCheckBox{padding:0 6px;} QCheckBox::indicator{width:11px;height:11px;border:1px solid #6c737e;} "
                           "QCheckBox::indicator:checked{background:#e2b54a;border:1px solid #e2b54a;}")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self._seen: dict[str, tuple] = {}    # newest ICE / big print / old order / wall end already shown, per market
        self._flash_until = 0.0
        self._last_sound = 0.0
        self._step_key = None
        self._step = 1
        # remembered between starts: view, on-top, sound, window place and size, splitter, last market
        self.settings = QSettings("OrderflowDOM", os.environ.get("ORDERFLOWDOM_SETTINGS", "OrderflowDOM"))
        if self.bound:                      # every bound window keeps its own place, size and view
            self.settings.beginGroup("window_" + markets[0].cfg.name)
        self.has_saved_place = self.settings.value("geometry") is not None
        self.split = split
        geo = self.settings.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        sp = self.settings.value("splitter")
        if sp is not None:
            split.restoreState(sp)
        last = self.settings.value("market", "")
        if last in self.markets:
            self.pick.setCurrentText(last)
        mode = self.settings.value("mode", "5 min")
        self.mode.setCurrentText(mode if mode in MODES else "5 min")
        self.sound.setChecked(self.settings.value("sound", "true") == "true")
        self.follow.setChecked(self.settings.value("follow", "true") == "true")
        self.follow.toggled.connect(lambda on: self.settings.setValue("follow", "true" if on else "false"))
        self.chart_dir = default_dir()
        self._chart_mtime = {n: self._mtime(self._chart_file(n)) for n in self.markets}   # only later changes count
        if self.settings.value("on_top", "false") == "true":
            self.on_top.setChecked(True)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.on_top.toggled.connect(self._set_on_top)
        self.sound.toggled.connect(lambda on: self.settings.setValue("sound", "true" if on else "false"))
        self.pick.currentTextChanged.connect(self._switch)
        self.mode.currentTextChanged.connect(self._set_mode)
        self._set_mode(self.mode.currentText())

    # ------------------------------------------------------------- controls
    def _set_on_top(self, on: bool) -> None:
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on)
        self.show()          # changing a window flag hides the window
        self.settings.setValue("on_top", "true" if on else "false")

    def _set_mode(self, name: str) -> None:
        seconds, interval, _ = MODES.get(name, MODES["5 min"])
        self.stack.setCurrentWidget(self.bar_table if seconds else self.tape)
        self.timer.start(interval)
        self._step_key = None
        self.settings.setValue("mode", name)
        self.refresh()

    def closeEvent(self, ev) -> None:
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.split.saveState())
        self.settings.setValue("market", self.pick.currentText())
        super().closeEvent(ev)

    def _switch(self, _name: str) -> None:
        self.ladder.center = None
        self._step_key = None
        self.refresh()

    @staticmethod
    def _mtime(path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _chart_file(self, feed: str):
        return self.chart_dir / f"chart_{feed}.txt"

    def _follow_chart(self) -> None:
        """Follow the MT5 chart of this window's market(s).

        The indicator writes chart_<feed>.txt when its chart is opened, switched or clicked.
        A bound window only reads its own market's file, so two windows never fight over one click.
        """
        if not self.follow.isChecked():
            return
        changed = []
        for feed in self.markets:
            mtime = self._mtime(self._chart_file(feed))
            if mtime != self._chart_mtime.get(feed):
                self._chart_mtime[feed] = mtime
                changed.append((mtime, feed))
        if not changed:
            return
        feed = max(changed)[1]
        try:
            seconds = int(self._chart_file(feed).read_text(encoding="ascii", errors="replace").strip().split(",")[1])
        except (OSError, ValueError, IndexError):
            return
        if feed != self.pick.currentText():
            self.pick.setCurrentText(feed)
        if self.mode.currentText() != "Tick":           # the tick view is a deliberate choice: leave it
            want = "5 min" if seconds <= 300 else "15 min"
            if want != self.mode.currentText():
                self.mode.setCurrentText(want)

    # -------------------------------------------------------------- refresh
    def _ladder_step(self, m: Market, seconds: int, fallback: int) -> int:
        """Ticks per ladder row; recomputed only when a bar finishes, so the grid does not jump."""
        if not seconds:
            return 1
        with m.lock:
            bars = list(m.bars[seconds].bars)
        last_done = max((b.start_ns for b in bars if b.done), default=0)
        key = (m.cfg.name, seconds, last_done)
        if key != self._step_key:
            self._step_key = key
            self._step = ladder_step_ticks(bars, m.cfg.tick_int, fallback)
        return self._step

    def _alert(self, name: str, v: MarketView) -> None:
        newest = (v.ice[-1].ts_ns if v.ice else 0, v.big[-1].ts_ns if v.big else 0,
                  v.olds[-1].ts_ns if v.olds else 0, v.wall_ends[-1].ts_ns if v.wall_ends else 0)
        seen = self._seen.get(name)
        self._seen[name] = newest
        if seen is None or v.loading or newest == seen:
            return
        parts = []
        if newest[0] > seen[0]:
            i = v.ice[-1]
            parts.append(f"<span style='color:#4fb3d9'>ICE {'bid' if i.side == 'B' else 'ask'} "
                         f"{fmt_price(i.price / 1e9, v.tick)}  +{i.hidden} hidden</span>")
        if newest[1] > seen[1]:
            b = v.big[-1]
            parts.append(f"<span style='color:#e2b54a'>BIG {'buy' if b.side == 'B' else 'sell'} {b.size} @ "
                         f"{fmt_price(b.price / 1e9, v.tick)}</span>")
        if newest[2] > seen[2]:
            o = v.olds[-1]
            parts.append(f"<span style='color:{'#2e8b62' if o.side == 'B' else '#b4454f'}'>OLD ORDERS "
                         f"{'buy' if o.side == 'B' else 'sell'} {o.size} @ {fmt_price(o.price / 1e9, v.tick)}</span>")
        # Ended large orders are NOT announced: on YM 2026-11-25 there were 1,315 in one day and 94 % of
        # them were simply cancelled. They show as a note in the ladder and go to the event log.
        if not parts:
            return
        t = datetime.fromtimestamp(max(newest) / 1e9, TZ).strftime("%H:%M:%S")
        self.event_line.setText(f"<b>{t}  " + "   ".join(parts) + "</b>")
        self._flash_until = time.time() + 20
        if self.sound.isChecked() and time.time() - self._last_sound > 3:
            self._last_sound = time.time()
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

    def refresh(self) -> None:
        self._follow_chart()
        m = self.markets.get(self.pick.currentText())
        if m is None:
            return
        seconds, _, fallback = MODES.get(self.mode.currentText(), MODES["5 min"])
        step = self._ladder_step(m, seconds, fallback)
        self.ladder.set_step(step)
        need = (self.ladder.rows() // 2 + 2) * step
        v = m.view(range_ticks=max(150, m.cfg.wall_range_ticks, need))
        col = STATUS_COLOR.get(v.status, "#6c737e")
        age = ""
        if v.ts_ns:
            age = datetime.fromtimestamp(v.ts_ns / 1e9, TZ).strftime(" %H:%M:%S")
        if v.lag_ms is not None:
            age += f"  lag {v.lag_ms:.0f} ms"
        if v.loading:
            age += "  fast-forward"
        if step > 1:
            age += f"  row {step * v.tick:g}"
        self.status.setText(f"<span style='color:{col}'>● {v.status}</span>{age}  <span style='color:#6c737e'>{v.message}</span>")
        prof = ""
        if v.profile:
            prof = "  POC {}  VAH {}  VAL {}".format(*(fmt_price(x, v.tick) for x in v.profile))
        ice = ""
        if v.ice:
            i = v.ice[-1]
            t = datetime.fromtimestamp(i.ts_ns / 1e9, TZ).strftime("%H:%M")
            ice = (f"   <span style='color:#4fb3d9'>ICE {len(v.ice)}: last {'bid' if i.side == 'B' else 'ask'} "
                   f"{fmt_price(i.price / 1e9, v.tick)} +{i.hidden} {t}</span>")
        self.stats.setText(f"CVD {fmt_signed(v.cvd)}   Δ1m {fmt_signed(v.delta_1m)}   Δ5m {fmt_signed(v.delta_5m)}   Vol {v.volume:,}".replace(",", ".") + prof + ice)
        self._alert(m.cfg.name, v)
        if time.time() > self._flash_until and self.event_line.text():
            self.event_line.setText("")
        self.ladder.set_view(v)
        if seconds:
            self.bar_table.set_view(v, seconds)
        else:
            self.tape.set_view(v)
        self.cvd.set_view(v)


def run_gui(markets: list[Market], one_window: bool = False) -> int:
    """One window per market, each bound to its market; one_window=True gives a single window with a market switch."""
    app = QApplication.instance() or QApplication([])
    if one_window or len(markets) == 1:
        wins = [MainWindow(markets, bound=len(markets) == 1)]
    else:
        wins = [MainWindow([m], bound=True) for m in markets]
    x = 40
    for w in wins:
        if not w.has_saved_place and len(wins) > 1:     # first start: narrow windows side by side
            w.resize(560, 900)
            w.move(x, 40)
            x += 580
        w.show()
    return app.exec()          # ends when the last window is closed
