"""Render the window from simulated data (no market data involved) for the README.

Runs the simulator on a fast artificial clock, so an hour of bars exists in
seconds, then saves the 5 min view and the narrow tick view.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ.setdefault("ORDERFLOWDOM_SETTINGS", "OrderflowDOM-screenshot")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import orderflow.feeds.simulator as sim  # noqa: E402
from orderflow.gui import MainWindow  # noqa: E402
from orderflow.market import FeedConfig, Market  # noqa: E402


def main() -> int:
    minutes = int(sys.argv[1]) if len(sys.argv) > 1 else 75
    market = Market(FeedConfig(name="NQ", tick=0.25, big_print=120, wall_range_ticks=160))
    feed = sim.SimulatedFeed(market, 21000.0, seed=7)
    clock = {"ns": 1_795_618_800 * 1_000_000_000}        # a fixed 5 minute boundary
    real = sim.time.time_ns
    sim.time.time_ns = lambda: clock["ns"]
    try:
        feed._seed_book()
        market.set_status("SIM", "simulated data")
        step_ns = 25_000_000                              # 40 simulated events per second
        for i in range(minutes * 60 * 40):
            clock["ns"] += step_ns
            feed._step()
            if i % 400 == 0:
                market.view()                             # lets the large-order tracker see the book
    finally:
        sim.time.time_ns = real
    market.wall_ns = real()                               # so the status does not flip to QUIET

    app = QApplication.instance() or QApplication([])
    QSettings("OrderflowDOM", "OrderflowDOM-screenshot").clear()
    win = MainWindow([market])
    win.timer.stop()
    win.resize(1150, 760)
    win.show()
    win.refresh()
    app.processEvents()
    win.grab().save(str(HERE / "docs" / "screenshot_5min.png"))
    win.mode.setCurrentText("Tick")
    win.timer.stop()
    win.resize(420, 760)
    win.split.setSizes([420, 0])
    win.refresh()
    app.processEvents()
    win.grab().save(str(HERE / "docs" / "screenshot_ladder.png"))
    win.close()
    QSettings("OrderflowDOM", "OrderflowDOM-screenshot").clear()
    v = market.view()
    print("bars", len(v.bars[300]), "| ice", len(v.ice), "| big", len(v.big), "| wall ends", len(v.wall_ends))
    sys.stdout.flush()
    os._exit(0)          # skip Qt's offscreen teardown, which crashes on some Windows setups


if __name__ == "__main__":
    sys.exit(main())
