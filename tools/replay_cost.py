"""Free cost estimate for a historical replay (metadata.get_cost, nothing billed).
The API key comes from DATABENTO_API_KEY and is never printed.
"""
from __future__ import annotations

import sys

import databento as db

WINDOWS = [
    ("mbo", "2026-11-25T02:00", "2026-11-25T15:30"),
    ("mbo", "2026-11-25T02:00", "2026-11-25T15:45"),
    ("mbo", "2026-11-25T02:00", "2026-11-25T16:00"),
]


def main() -> int:
    client = db.Historical()
    sym = sys.argv[1] if len(sys.argv) > 1 else "NQ.v.0"
    for schema, start, end in WINDOWS:
        kw = dict(dataset="GLBX.MDP3", symbols=[sym], stype_in="continuous",
                  schema=schema, start=start, end=end)
        try:
            cost = client.metadata.get_cost(**kw)
            size = client.metadata.get_billable_size(**kw)
            print(f"{schema:7s} {start} -> {end}: {cost:8.4f} USD  {size/1e6:9.1f} MB")
        except Exception as exc:
            print(schema, start, end, "ERROR", type(exc).__name__, str(exc)[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
