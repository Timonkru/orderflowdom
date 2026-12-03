"""Free metadata probe: which datasets/schemas exist and which contract each
continuous symbol resolves to. Uses only metadata/symbology endpoints (no
billed data). The API key comes from DATABENTO_API_KEY and is never printed.
"""
from __future__ import annotations

import datetime as dt
import sys

import databento as db

FEEDS = [
    ("GLBX.MDP3", "NQ.c.0"),
    ("GLBX.MDP3", "YM.c.0"),
    ("XEUR.EOBI", "FDAX.c.0"),
]


def main() -> int:
    client = db.Historical()
    datasets = client.metadata.list_datasets()
    print("datasets with GLBX/XEUR/IFEU/IFLL:",
          [d for d in datasets if d.split(".")[0] in ("GLBX", "XEUR", "IFEU", "IFLL")])
    for ds in sorted({f[0] for f in FEEDS}):
        print(ds, "schemas:", client.metadata.list_schemas(ds))
        rng = client.metadata.get_dataset_range(ds)
        print(ds, "range:", rng)

    end = dt.date.today()
    start = end - dt.timedelta(days=5)
    for ds, sym in FEEDS:
        try:
            res = client.symbology.resolve(
                dataset=ds, symbols=[sym], stype_in="continuous",
                stype_out="instrument_id", start_date=start, end_date=end)
            print(ds, sym, "->", res.get("result"), "not_found:", res.get("not_found"))
        except Exception as exc:  # report and continue with the next feed
            print(ds, sym, "ERROR", type(exc).__name__, exc)
        try:
            raw = client.symbology.resolve(
                dataset=ds, symbols=[sym], stype_in="continuous",
                stype_out="raw_symbol", start_date=start, end_date=end)
            print(ds, sym, "raw ->", raw.get("result"))
        except Exception as exc:
            print(ds, sym, "raw ERROR", type(exc).__name__, exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
