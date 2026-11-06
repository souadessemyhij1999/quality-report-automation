"""Weekly quality report for management, built from the workflow database.

    python -m qra.reports --week-ending 2026-10-30     # reports/weekly/<date>.html + .pdf

Contents: the week's lots and decisions, supplier scorecard, the most frequent nonconforming characteristics,
how much went through without a person and where the rest waited, open items past their SLA, and the audit
chain status with the latest hash (printed in the report so the log can't be rewritten unnoticed afterwards).
The text at the top is built from the numbers; a Copilot narrative (AI Builder prompt) can replace it in the
Microsoft build, subject to the same grounding check as the document summaries.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from jinja2 import Environment, select_autoescape  # noqa: E402

from .audit import AuditLog  # noqa: E402
from .policy import ROOT, load  # noqa: E402
from .workflow import DB  # noqa: E402

TEMPLATE = Path(__file__).parent / "templates" / "weekly.html"
QUEUE_NAMES = {"data_review": "Data check", "quality_decision": "Quality decision", "qm_approval": "QM approval",
               "supplier_request": "Waiting for supplier", "failed": "Processing failed", "dead_letter": "Dead letter",
               "received": "Not yet processed"}


def frames(db: str | Path = DB) -> dict[str, pd.DataFrame]:
    con = sqlite3.connect(str(db))
    docs = pd.read_sql("select * from documents", con)
    audit = pd.read_sql("select seq, at, actor, action, doc_id, payload from audit", con)
    rows, chars = [], []
    for r in docs.itertuples():
        val = json.loads(r.validation) if r.validation else {}
        can = val.get("canonical", {})
        ex = val.get("exceptions", [])
        rows.append({"doc_id": r.doc_id, "received": pd.Timestamp(r.received), "status": r.status,
                     "decision": r.decision, "decided_by": r.decided_by, "booked_at": r.booked_at,
                     "supplier_no": can.get("supplier_no"), "supplier_name": can.get("supplier_name"),
                     "part_no": can.get("part_no"), "part_name": can.get("part_name"), "lot_no": can.get("lot_no"),
                     "lot_size": can.get("lot_size"), "sample_size": can.get("sample_size"),
                     "n_chars": can.get("n_characteristics"), "n_nok": can.get("n_nok"),
                     "exceptions": [e["code"] for e in ex], "straight_through": r.decided_by == "auto",
                     "summary": (json.loads(r.summary) or {}).get("text") if r.summary else None})
        for c in val.get("characteristics", []):
            chars.append({"doc_id": r.doc_id, "part_no": can.get("part_no"), "supplier_name": can.get("supplier_name"),
                          "characteristic": c["characteristic"], "critical": c["critical"],
                          "nok": "nok" in (c.get("stated"), c.get("computed"))})
    d = pd.DataFrame(rows)
    d["week"] = d.received.dt.to_period("W-SUN").dt.start_time
    audit["at"] = pd.to_datetime(audit["at"], utc=True).dt.tz_localize(None)
    d["booked_at"] = pd.to_datetime(d.booked_at, utc=True).dt.tz_localize(None)
    arrived = audit[audit.action == "received"].groupby("doc_id")["at"].min()
    d["arrived_at"] = d.doc_id.map(arrived)
    # why the document needed a person: the exceptions of its *first* check (later checks run on corrected data)
    first = audit[audit.action == "validated"].sort_values("seq").groupby("doc_id").first()
    initial = {k: json.loads(v).get("exceptions", []) for k, v in first.payload.items()}
    d["exceptions"] = d.doc_id.map(lambda x: initial.get(x, []))
    return {"docs": d, "chars": pd.DataFrame(chars), "audit": audit}


def _png(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight")
    plt.close(fig)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def build_context(db: str | Path, week_ending: date) -> dict:
    pol = load()
    f = frames(db)
    d, ch, au = f["docs"], f["chars"], f["audit"]
    d = d[d.status != "superseded"]
    end = pd.Timestamp(week_ending) + pd.Timedelta(days=1)
    start = end - pd.Timedelta(days=7)
    wk = d[(d.received >= start) & (d.received < end)]
    upto = d[d.received < end]
    booked = upto[upto.status == "booked"]
    booked_wk = wk[wk.status == "booked"]
    # supplier scorecard over the last 8 weeks
    s8 = booked[booked.received >= end - pd.Timedelta(weeks=8)]
    sc = s8.groupby("supplier_name").agg(lots=("doc_id", "size"),
                                         rejected=("decision", lambda x: int((x == "reject").sum())),
                                         conditional=("decision", lambda x: int((x == "conditional").sum())),
                                         stp=("straight_through", "mean")).reset_index()
    sc["reject_rate"] = (sc.rejected + sc.conditional) / sc.lots
    rr = sc.reject_rate
    sc["rating"] = pd.cut(rr, [-1, 0.05, 0.15, 2], labels=["green", "amber", "red"]).astype(str)
    sc = sc.sort_values("reject_rate", ascending=False)
    # Pareto of NOK characteristics, 8 weeks
    c8 = ch[ch.doc_id.isin(s8.doc_id)]
    par = c8[c8.nok].groupby(["characteristic"]).agg(nok=("nok", "size"), critical=("critical", "max"),
                                                     suppliers=("supplier_name", lambda x: ", ".join(sorted(set(x))))
                                                     ).sort_values("nok", ascending=False).head(8).reset_index()
    # open items
    sla = pol["approvals"]["sla_hours"]
    open_ = upto[~upto.status.isin(["booked", "superseded"])].copy()
    now = pd.Timestamp(datetime.combine(week_ending, datetime.min.time()) + timedelta(hours=18))
    open_["age_h"] = (now - open_.received).dt.total_seconds() / 3600
    open_["sla_h"] = open_.status.map(lambda s: sla.get(s, sla.get("quality_decision")))
    open_["overdue"] = open_.age_h > open_.sla_h
    # trend over all weeks
    tr = upto.groupby("week").agg(lots=("doc_id", "size"),
                                  stp=("straight_through", "mean"),
                                  rejected=("decision", lambda x: ((x == "reject") | (x == "conditional")).sum())).reset_index()
    fig, ax = plt.subplots(figsize=(6.4, 2.6))
    import matplotlib.dates as mdates

    ax.bar(tr.week, tr.lots, width=5, color="#c9d6ea", label="lots received")
    ax.bar(tr.week, tr.rejected, width=5, color="#c0392b", label="rejected / conditional")
    ax2 = ax.twinx()
    ax2.plot(tr.week, tr.stp * 100, "o-", color="#3a9e5f", ms=3, label="booked without a person (%)")
    ax2.set_ylim(0, 100)
    ax2.spines[["top"]].set_visible(False)
    ax.spines[["top", "right"]].set_visible(False)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=0, interval=2))
    ax.tick_params(axis="x", labelsize=7)
    ax.legend(loc="upper left", fontsize=7, frameon=False)
    ax2.legend(loc="upper right", fontsize=7, frameon=False)
    ax.set_title("Weekly lots, rejections and straight-through rate", loc="left", fontsize=9)
    trend_png = _png(fig)
    exc = pd.Series([e for es in wk.exceptions for e in es]).value_counts()
    ok, broken = AuditLog(sqlite3.connect(str(db))).verify()
    last_hash = sqlite3.connect(str(db)).execute("select hash from audit order by seq desc limit 1").fetchone()[0]
    n_wk, n_booked = len(wk), len(booked_wk)
    rej_wk = int(booked_wk.decision.isin(["reject", "conditional"]).sum())
    stp_wk = float(wk.straight_through.mean()) if n_wk else 0.0
    overdue = open_[open_.overdue]
    summary = (f"{n_wk} inspection reports came in this week; {n_booked} are booked, {int(stp_wk * 100)}% of all of "
               f"them without anyone touching them. {rej_wk} lot{'s' if rej_wk != 1 else ''} were rejected or released "
               f"under deviation. ")
    if len(sc):
        worst = sc.iloc[0]
        summary += (f"Over eight weeks, {worst.supplier_name} has the highest rejection rate "
                    f"({worst.reject_rate:.0%} of {worst.lots} lots). ")
    if len(par):
        summary += f"The most frequent nonconformity is '{par.iloc[0].characteristic}' ({par.iloc[0].nok}x). "
    summary += (f"{len(open_)} documents are open, {len(overdue)} of them past their SLA." if len(open_)
                else "Nothing is open.")
    return {
        "week_ending": week_ending, "week_start": (end - pd.Timedelta(days=7)).date(), "policy_version": pol["version"],
        "summary": summary,
        "kpi": {"received": n_wk, "booked": n_booked, "stp": f"{stp_wk:.0%}", "rejected": rej_wk,
                "open": len(open_), "overdue": len(overdue)},
        "decisions": booked_wk.decision.value_counts().to_dict(),
        "scorecard": sc.to_dict("records"), "pareto": par.to_dict("records"),
        "open": [{"doc_id": r.doc_id, "queue": QUEUE_NAMES.get(r.status, r.status),
                  "supplier": r.supplier_name if isinstance(r.supplier_name, str) else "(not read yet)",
                  "part": r.part_no if isinstance(r.part_no, str) else "-", "age_h": int(r.age_h), "sla_h": int(r.sla_h), "overdue": bool(r.overdue)}
                 for r in open_.sort_values("age_h", ascending=False).itertuples()],
        "exceptions": [{"code": k, "n": int(v), "text": pol["exceptions"][k]["text"]} for k, v in exc.items()],
        "rejected": [{"doc_id": r.doc_id, "supplier": r.supplier_name, "part": f"{r.part_no} {r.part_name or ''}",
                      "decision": r.decision, "by": r.decided_by, "summary": r.summary}
                     for r in booked_wk[booked_wk.decision.isin(["reject", "conditional"])].itertuples()],
        "trend": trend_png, "audit_ok": ok, "audit_broken": broken, "audit_hash": last_hash,
        "audit_events": int(len(au)),
    }


def weekly_html(db, week_ending: date) -> str:
    env = Environment(autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    return env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**build_context(db, week_ending))


def html_to_pdf(html: str, out: Path):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.set_content(html, wait_until="load")
        pg.pdf(path=str(out), format="A4", print_background=True,
               margin={"top": "14mm", "bottom": "14mm", "left": "12mm", "right": "12mm"})
        b.close()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--week-ending", default="2026-10-30")
    ap.add_argument("--out", default=str(ROOT / "reports" / "weekly"))
    ap.add_argument("--no-pdf", action="store_true")
    a = ap.parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    wk = date.fromisoformat(a.week_ending)
    html = weekly_html(a.db, wk)
    (out / f"{wk}.html").write_text(html, encoding="utf-8")
    if not a.no_pdf:
        html_to_pdf(html, out / f"{wk}.pdf")
    print("wrote", out / f"{wk}.html")


if __name__ == "__main__":
    main()
