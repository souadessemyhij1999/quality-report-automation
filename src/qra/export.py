"""Power BI tables from the workflow database (the CSVs the TMDL model in power-platform/power-bi reads).

    python -m qra.export        # -> exports/*.csv

In the Microsoft build Power BI reads the SharePoint lists directly; these CSVs have the same columns so the model
can be opened and checked without a tenant.
"""
from __future__ import annotations

import pandas as pd

from .policy import ROOT
from .reports import frames
from .workflow import DB

OUT = ROOT / "exports"


def export(db=DB, out=OUT):
    out.mkdir(parents=True, exist_ok=True)
    f = frames(db)
    d = f["docs"].copy()
    d = d[d.status != "superseded"]
    d["hours_to_book"] = ((d.booked_at - d.arrived_at).dt.total_seconds() / 3600).round(2)
    d["exception_count"] = d.exceptions.str.len()
    ex = d[["doc_id", "exceptions"]].explode("exceptions").dropna().rename(columns={"exceptions": "code"})
    d = d.drop(columns=["exceptions", "summary"])
    d["received"] = d.received.dt.date
    d["week"] = d.week.dt.date
    d["booked_at"] = d.booked_at.dt.strftime("%Y-%m-%d %H:%M")
    d["arrived_at"] = d.arrived_at.dt.strftime("%Y-%m-%d %H:%M")
    a = f["audit"].copy()
    a["at"] = a["at"].dt.strftime("%Y-%m-%d %H:%M")
    a = a.drop(columns=["payload"])
    sup = pd.read_csv(ROOT / "data" / "master" / "suppliers.csv", dtype=str).drop(columns=["capability"])
    tables = {"documents": d, "characteristics": f["chars"], "exceptions": ex, "audit": a, "suppliers": sup}
    for name, t in tables.items():
        t.to_csv(out / f"{name}.csv", index=False)
    return tables


if __name__ == "__main__":
    for k, v in export().items():
        print(f"{k:16s} {len(v)} rows")
