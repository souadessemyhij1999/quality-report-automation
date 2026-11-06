"""Run 16 weeks of goods-receipt operations through the workflow, people included, for the dashboard and reports.

    python -m qra.demo           # -> data/workflow.db

Every document is ingested on its received date and processed. Then the simulated team does what the queues ask:
data stewards check flagged fields against the document (here: against the ground truth, which is what a careful
person reading the page would get), key in reports with an unknown layout, quality engineers decide NOK lots, the QM
head approves conditional releases, and suppliers resend unreadable scans as PDFs. The last few days are left
unworked, so the reports show a realistic backlog. Names of the team are invented.
"""
from __future__ import annotations

import json
import random
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from .cache import cached_read
from .docgen import render_pdf
from .policy import ROOT
from .workflow import DB, Workflow, WorkflowError

DOCS = ROOT / "data" / "docs"
RESENT = ROOT / "data" / "docs_resent"
STEWARDS = ["A. Keller", "M. Yilmaz"]
ENGINEERS = ["S. Brandt", "T. Okafor"]
QM_HEAD = "U. Richter"
CUTOFF_DAYS = 4                      # documents received in the last 4 days are still waiting


class Clock:
    def __init__(self):
        self.t = datetime(2026, 7, 6, 8, tzinfo=timezone.utc)

    def __call__(self):
        return self.t.isoformat(timespec="seconds")

    def at(self, d: date, hours: float):
        self.t = datetime.combine(d, time(7), tzinfo=timezone.utc) + timedelta(hours=hours)


def gt_record(g: dict) -> dict:
    f = {k: {"value": v, "raw": str(v) if v is not None else "", "conf": 100.0} for k, v in g["fields"].items()}
    rows = []
    for r in g["rows"]:
        rows.append({"char_no": r["char_no"], "characteristic": r["characteristic"], "nominal": r["nominal"],
                     "upper_tol": r["upper_tol"], "lower_tol": r["lower_tol"], "min": r["min"], "max": r["max"],
                     "result": "ok" if r["stated_ok"] else "nok", "type": r["type"], "conf": 100.0})
    return {"fields": f, "rows": rows, "page_conf": 100.0, "source": "manual", "table_found": True}


def steward_pass(wf: Workflow, doc: str, g: dict, actor: str):
    """Fix what's wrong, clear what's right, key in what's unreadable. Up to a few rounds (re-validation can
    reveal the next issue)."""
    for _ in range(25):
        d = wf.get(doc)
        if d["status"] != "data_review":
            return d["status"]
        open_ = [e for e in d["validation"]["open"] if e["severity"] == "data"]
        codes = {e["code"] for e in open_}
        rec = d["record"]
        if ("UNKNOWN_FORMAT" in codes or not rec["rows"] or "CHARACTERISTICS_MISSING" in codes) and rec.get("source") != "manual":
            wf.manual_entry(doc, gt_record(g), actor, "layout not recognised / table incomplete: keyed in from the PDF")
            continue
        fixed = False
        for k, v in g["fields"].items():
            got = (rec["fields"].get(k) or {}).get("value")
            if isinstance(v, int) and got is not None:
                same = str(got) == str(v)
            else:
                same = (got or None) == (v or None)
            if not same and v not in (None, ""):
                wf.correct(doc, k, v, actor, "checked against the original document")
                fixed = True
                break
        if fixed:
            continue
        for i, (r, t) in enumerate(zip(rec["rows"], g["rows"])):
            for col in ("min", "max", "nominal"):
                tv = t[col]
                if r.get(col) != tv and not (r.get(col) is None and tv is None):
                    if col in ("min", "max") and g["layout"] in ("C", "D"):
                        worst = t["max"] if abs(t["max"] - t["nominal"]) >= abs(t["min"] - t["nominal"]) else t["min"]
                        if r.get(col) == worst:
                            continue
                        tv = worst
                    wf.correct(doc, f"row:{i}:{col}", tv, actor, "checked against the original document")
                    fixed = True
                    break
            if fixed:
                break
            want = "ok" if t["stated_ok"] else "nok"
            if r.get("result") != want:
                wf.correct(doc, f"row:{i}:result", want, actor, "checked against the original document")
                fixed = True
                break
        if fixed:
            continue
        for e in open_:                       # what's left is right on the page: confirm and clear
            reason = {"MISSING_FIELD": "missing on the supplier's report; supplier reminded",
                      "LOW_CONFIDENCE": "value checked against the PDF, correct",
                      "UNPARSEABLE": "checked against the PDF",
                      "DUPLICATE_REPORT": "supplier resent the same report number; second lot confirmed with supplier",
                      "PART_NOT_FROM_SUPPLIER": "purchasing confirmed one-off source approval"}.get(e["code"], "checked")
            try:
                wf.clear(doc, e["code"], e["field"], actor, reason)
            except WorkflowError:
                pass
    d = wf.get(doc)
    if d["status"] == "data_review" and d["record"].get("source") != "manual":   # still not clean: key it in
        wf.manual_entry(doc, gt_record(g), actor, "too many misreads; keyed in from the PDF")
        return steward_pass(wf, doc, g, actor)
    return wf.get(doc)["status"]


def engineer_pass(wf: Workflow, doc: str, g: dict, actor: str, rng: random.Random):
    d = wf.get(doc)
    if d["status"] != "quality_decision":
        return d["status"]
    chars = d["validation"]["characteristics"]
    nok = any("nok" in (c.get("stated"), c.get("computed")) for c in chars)
    codes = {e["code"] for e in d["validation"]["open"]}
    if nok:
        if g["fields"]["decision"] == "conditional" or rng.random() < 0.2:
            dev = g["fields"].get("deviation_no") or f"DEV-2026-{rng.randrange(100, 999)}"
            return wf.decide(doc, "conditional", actor, "function not affected; 100% sorting at supplier", dev)
        return wf.decide(doc, "reject", actor, "lot blocked, return to supplier, 8D requested")
    if "SAMPLE_TOO_SMALL" in codes and rng.random() < 0.5:
        return wf.decide(doc, "reject", actor, "re-inspection with the required sample size requested")
    return wf.decide(doc, "accept", actor, "checked: " + ", ".join(sorted(codes)) + "; no impact on this lot")


def main(out: Path = DB, seed: int = 3):
    """Event-driven, so the audit log's timestamps only ever go forward, as they would in production."""
    import heapq

    if out.exists():
        out.unlink()
    rng = random.Random(seed)
    clock = Clock()
    wf = Workflow(out, read=cached_read, clock=clock)
    gts = sorted((json.loads(p.read_text(encoding="utf-8")) for p in DOCS.glob("IR-*.json")),
                 key=lambda g: (g["received"], g["doc_id"]))
    last_day = max(date.fromisoformat(g["received"]) for g in gts)
    RESENT.mkdir(parents=True, exist_ok=True)
    start = datetime.combine(date.fromisoformat(gts[0]["received"]), time(7), tzinfo=timezone.utc)
    events: list = []
    n = 0

    def at(t: datetime, step: str, g: dict, doc: str | None = None):
        nonlocal n
        n += 1
        heapq.heappush(events, (t, n, step, g["doc_id"], doc, g))

    for k, g in enumerate(gts):
        d = date.fromisoformat(g["received"])
        at(datetime.combine(d, time(7), tzinfo=timezone.utc) + timedelta(hours=1 + (k % 9) * 0.7), "ingest", g)
    while events:
        t, _, step, _, doc, g = heapq.heappop(events)
        clock.t = max(clock.t, t, start)
        rec_day = date.fromisoformat(g["received"])
        if step == "ingest":
            doc = wf.ingest(DOCS / g["file"], rec_day, doc_id=g["doc_id"])
            wf.process(doc)
            if (last_day - rec_day).days >= CUTOFF_DAYS and wf.get(doc)["status"] != "booked":
                at(t + timedelta(hours=2 + rng.expovariate(1 / 6)), "people", g, doc)
            continue
        st = wf.get(doc)["status"]
        if step == "resent":
            new = RESENT / f"{g['doc_id']}-resent.pdf"
            render_pdf(g, g["layout"], new)
            new_id = wf.supplier_resubmitted(doc, new, clock.t.date())
            wf.process(new_id)
            if wf.get(new_id)["status"] != "booked":
                at(t + timedelta(hours=1 + rng.expovariate(1 / 4)), "people", g, new_id)
            continue
        if st == "data_review":
            st = steward_pass(wf, doc, g, rng.choice(STEWARDS))
        if st == "supplier_request":
            if step == "people":           # ask once; the supplier answers in a few days
                at(t + timedelta(days=rng.randint(2, 5)), "resent", g, doc)
            continue
        if st == "quality_decision" and step != "engineer":
            at(t + timedelta(hours=4 + rng.expovariate(1 / 10)), "engineer", g, doc)
            continue
        if st == "quality_decision":
            eng = rng.choice(ENGINEERS)
            if eng in wf._correctors(doc):
                eng = [e for e in ENGINEERS if e != eng][0]
            st = engineer_pass(wf, doc, g, eng, rng)
            if st == "qm_approval":
                at(t + timedelta(hours=6 + rng.expovariate(1 / 8)), "qm", g, doc)
            continue
        if st == "qm_approval" and step == "qm":
            wf.approve_conditional(doc, QM_HEAD, True, "deviation accepted; supplier 8D due in 10 days")
    from collections import Counter
    print(Counter(r["status"] for r in wf.queue()), "chain ok:", wf.audit.verify())


if __name__ == "__main__":
    main()
