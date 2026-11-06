"""Everything in the README's results section.

    python -m qra.cache && python -m qra.sroie && python -m qra.evaluate

Synthetic inspection reports (400, ground truth known):
  1. extraction accuracy per field, layout and scan quality
  2. routing: share booked straight-through, and how many of those are wrong ("silent errors"), for three policies:
     trust the OCR, add a confidence threshold, the full rule set
  3. catch rate per injected document error, and for genuinely nonconforming lots
  4. review workload per queue
  5. grounding check: false alarms on correct summaries, detection of planted mistakes
  6. audit log: tampering is detected
Real scans (SROIE, 626 receipts):
  7. field accuracy, and the booked-vs-wrong trade-off of confidence routing on real paper
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from . import score  # noqa: E402
from .cache import cached_read  # noqa: E402
from .policy import ROOT  # noqa: E402
from .summarize import grounding_check, template_summary  # noqa: E402
from .workflow import Workflow  # noqa: E402

DOCS = ROOT / "data" / "docs"
REPORTS = ROOT / "reports"
FIG = REPORTS / "figures"
plt.rcParams.update({"figure.dpi": 110, "font.size": 9, "axes.spines.top": False, "axes.spines.right": False,
                     "axes.grid": True, "grid.alpha": 0.25})
BLUE, ORANGE, GREEN, RED, GREY = "#2a6fbb", "#e07b39", "#3a9e5f", "#c0392b", "#7f8c8d"
QUAL = ["digital", "scan_clean", "scan_degraded", "scan_bad"]

# which exception codes count as "caught" for each injected document error
CATCHES = {"result_wrong": {"RESULT_CONTRADICTS_VALUES"}, "sample_too_small": {"SAMPLE_TOO_SMALL"},
           "outdated_revision": {"OUTDATED_REVISION"}, "missing_field": {"MISSING_FIELD", "UNPARSEABLE"},
           "decision_inconsistent": {"DECISION_INCONSISTENT"}, "duplicate_report": {"DUPLICATE_REPORT"},
           "part_not_from_supplier": {"PART_NOT_FROM_SUPPLIER"}}


def run_workflow() -> tuple[pd.DataFrame, Workflow]:
    gts = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(DOCS.glob("IR-*.json"))]
    gts.sort(key=lambda g: (g["received"], g["doc_id"]))
    tmp = Path(tempfile.mkdtemp()) / "eval.db"
    wf = Workflow(tmp, read=cached_read)
    rows = []
    for g in gts:
        doc = wf.ingest(DOCS / g["file"], date.fromisoformat(g["received"]), doc_id=g["doc_id"])
        status = wf.process(doc)
        d = wf.get(doc)
        rec = d["record"] or {"fields": {}, "rows": []}
        val = d["validation"] or {"exceptions": [], "canonical": {}}
        hits = score.field_hits(rec, g)
        canon = {"fields": {k: {"value": v} for k, v in val.get("canonical", {}).items()}}
        canon_hits = score.field_hits({"fields": {**rec["fields"], **canon["fields"]}}, g) if rec["fields"] else hits
        rh = score.row_hits(rec, g)
        codes = {e["code"] for e in val["exceptions"]}
        confs = [v.get("conf", 0) for k, v in rec["fields"].items() if k in score.FIELDS and v.get("value") not in (None, "")]
        rows.append({
            "doc_id": g["doc_id"], "received": g["received"], "layout": g["layout"], "quality": g["quality"], "status": status,
            "errors": g["errors"], "true_nok": g["true_nok"], "codes": sorted(codes),
            "fields_ok": sum(hits.values()), "fields_n": len(hits), "canon_ok": sum(canon_hits.values()),
            "field_hits": hits, "canon_hits": canon_hits,
            "rows_ok": sum(1 for h in rh if h["values"] and h["result"]), "rows_n": len(rh),
            "all_fields_ok": all(canon_hits.values()), "all_rows_ok": all(h["values"] and h["result"] for h in rh),
            "all_rows_booked_right": all(h["booked_right"] for h in rh),
            "min_conf": min(confs) if confs else 0.0, "page_conf": rec.get("page_conf", 0.0),
            "has_required": all(rec["fields"].get(k, {}).get("value") not in (None, "") for k in
                                ["report_no", "supplier_no", "part_no", "lot_no", "lot_size", "sample_size",
                                 "inspection_date", "decision"]),
            "stated_accept": (rec["fields"].get("decision") or {}).get("value") == "accept"
                             and not any(r.get("result") == "nok" for r in rec["rows"]),
            "summary": (d["summary"] or {}).get("text", ""), "canonical": val.get("canonical", {}),
            "characteristics": val.get("characteristics", []),
        })
    df = pd.DataFrame(rows)
    df["pilot"] = np.arange(len(df)) < 100          # first 100 by received date: thresholds were set on these
    df["correct"] = df.all_fields_ok & df.all_rows_booked_right
    df["clean"] = (df.errors.str.len() == 0) & ~df.true_nok
    return df, wf


def routing_policies(df: pd.DataFrame) -> pd.DataFrame:
    """Booked automatically = the document needs no person. Wrong = something about it is wrong: a misread value, a
    supplier mistake, or a nonconforming lot that nobody looked at."""
    # the two baselines still send lots the supplier itself marked NOK/rejected to a quality engineer; they just
    # believe everything the report says
    base = df.has_required & df.stated_accept
    pols = {
        "Trust the report (book if fields present and supplier says OK)": base,
        "+ OCR confidence threshold (all fields >= 80)": base & (df.min_conf >= 80) & (df.page_conf >= 70),
        "Full rule set (this project)": df.status == "booked",
    }
    out = []
    for name, booked in pols.items():
        wrong = booked & ~(df.correct & df.clean)
        out.append({"policy": name, "booked": float(booked.mean()), "booked_n": int(booked.sum()),
                    "silent_errors": int(wrong.sum()), "silent_error_rate": float(wrong.sum() / max(booked.sum(), 1)),
                    "nok_lots_booked_unseen": int((booked & df.true_nok).sum()),
                    "misread_booked": int((booked & ~df.correct).sum())})
    return pd.DataFrame(out)


def catch_rates(df: pd.DataFrame) -> pd.DataFrame:
    out = []
    for err, codes in CATCHES.items():
        sub = df[df.errors.apply(lambda e, err=err: err in e)]
        if not len(sub):
            continue
        caught = sub.apply(lambda r, codes=codes: r.status != "booked" and bool(set(r.codes) & codes), axis=1)
        stopped = sub.status != "booked"
        out.append({"error": err, "n": len(sub), "caught_with_right_code": int(caught.sum()),
                    "stopped_any_reason": int(stopped.sum())})
    nok = df[df.true_nok]
    out.append({"error": "nonconforming lot (true NOK)", "n": len(nok),
                "caught_with_right_code": int(nok.codes.apply(lambda c: "NOK_LOT" in c or "RESULT_CONTRADICTS_VALUES" in c).sum()),
                "stopped_any_reason": int((nok.status != "booked").sum())})
    return pd.DataFrame(out)


def extraction_tables(df: pd.DataFrame) -> dict:
    by = {}
    for key, sub in (("layout", df), ("quality", df[df.layout != "D"]), ("quality_all_layouts", df)):
        g = sub.groupby(key if key != "quality_all_layouts" else "quality")
        by[key] = pd.DataFrame({
            "docs": g.size(), "field_acc": g.fields_ok.sum() / g.fields_n.sum(),
            "field_acc_after_master": g.canon_ok.sum() / g.fields_n.sum(),
            "row_acc": g.rows_ok.sum() / g.rows_n.sum(), "docs_fully_correct": g.correct.mean()}).round(3)
    per_field = defaultdict(list)
    for h in df[df.layout != "D"].canon_hits:
        for k, v in h.items():
            per_field[k].append(v)
    by["field"] = pd.Series({k: np.mean(v) for k, v in per_field.items()}).round(3).sort_values()
    return by


# ---------------------------------------------------------------------------------------------- grounding ------
def perturb(summary: str, canon: dict, chars: list[dict], kind: str, rng: random.Random):
    if kind == "changed_number":
        nums = [m for m in re.finditer(r"(?<![\w\-])\d+\.\d+(?![\w])", summary)]
        if not nums:
            return None
        m = rng.choice(nums)
        nd = len(m.group(0).split(".")[1])
        v = float(m.group(0)) + rng.choice([-1, 1]) * rng.choice([1, 2, 3, 5]) * 10 ** -nd
        return summary[:m.start()] + f"{v:.{nd}f}" + summary[m.end():]
    if kind == "wrong_decision":
        dec = canon.get("decision")
        new = {"accept": "rejected", "reject": "accepted", "conditional": "rejected"}.get(dec)
        old = {"accept": "accepted", "reject": "rejected", "conditional": "conditionally released"}.get(dec)
        return summary.replace(f"lot {old}", f"lot {new}") if new and f"lot {old}" in summary else None
    if kind == "invented_characteristic":
        from .validate import master
        here = {c["characteristic"] for c in chars}
        pool = sorted({c["characteristic"] for p in master().plans.values() for c in p} - here)
        return summary + f" {rng.choice(pool)} was also out of tolerance."
    if kind == "ok_claim":
        if not any("nok" in (c.get("stated"), c.get("computed")) for c in chars):
            return None
        return summary + " Otherwise all characteristics within tolerance, no defects found."
    if kind == "wrong_id":
        lot = canon.get("lot_no")
        if not lot or lot not in summary:
            return None
        digits = list(lot[1:])
        k = rng.randrange(len(digits))
        digits[k] = str((int(digits[k]) + 1) % 10) if digits[k].isdigit() else "7"
        return summary.replace(lot, lot[0] + "".join(digits))
    if kind == "blamed_ok_characteristic":
        ok = [c for c in chars if "nok" not in (c.get("stated"), c.get("computed"))]
        if not ok:
            return None
        return summary + f" {rng.choice(ok)['characteristic']} out of tolerance."
    raise KeyError(kind)


def grounding_eval(df: pd.DataFrame, seed: int = 5) -> pd.DataFrame:
    rng = random.Random(seed)
    sub = df[df.characteristics.str.len() > 0]
    kinds = ["changed_number", "wrong_decision", "invented_characteristic", "ok_claim", "wrong_id",
             "blamed_ok_characteristic"]
    out = []
    fa = [bool(grounding_check(template_summary(r.canonical, r.characteristics, []), r.canonical, r.characteristics))
          for r in sub.itertuples()]
    out.append({"case": "correct summaries (false alarms)", "n": len(fa), "flagged": int(sum(fa))})
    for k in kinds:
        n = det = 0
        for r in sub.itertuples():
            s = template_summary(r.canonical, r.characteristics, [])
            bad = perturb(s, r.canonical, r.characteristics, k, rng)
            if bad is None or bad == s:
                continue
            n += 1
            det += bool(grounding_check(bad, r.canonical, r.characteristics))
        out.append({"case": k.replace("_", " "), "n": n, "flagged": det})
    t = pd.DataFrame(out)
    t["rate"] = (t.flagged / t.n).round(3)
    return t


def audit_eval(wf: Workflow) -> dict:
    ok_before, _ = wf.audit.verify()
    n = wf.con.execute("select count(*) from audit").fetchone()[0]
    copy = sqlite3.connect(":memory:")
    wf.con.backup(copy)
    copy.execute("drop trigger audit_no_update")
    target = n // 2
    copy.execute("update audit set actor = actor || ' (edited)' where seq = ?", (target,))
    from .audit import AuditLog
    ok_after, broken = AuditLog(copy).verify()
    blocked = False
    try:
        wf.con.execute("update audit set actor = 'x' where seq = 1")
    except sqlite3.DatabaseError:
        blocked = True
    return {"events": int(n), "chain_ok": ok_before, "tamper_detected": not ok_after, "first_broken_seq": broken,
            "tampered_seq": target, "update_blocked_by_trigger": blocked}


# ---------------------------------------------------------------------------------------------- SROIE ----------
def sroie_eval() -> dict | None:
    p = REPORTS / "sroie_rows.csv"
    if not p.exists():
        return None
    r = pd.read_csv(p)
    if "dev" not in r:
        r["dev"] = np.arange(len(r)) < 40
    r = r[~r.dev.astype(bool)]          # the 40 receipts used to pick the OCR settings are left out
    r["both_ok"] = r.date_ok & r.total_ok
    curve = []
    for th in [0, 50, 60, 70, 80, 85, 90, 95]:
        for rule in (False, True):
            booked = r.date_found & r.total_found & (r[["date_conf", "total_conf"]].min(axis=1) >= th)
            if rule:
                booked &= r.total_repeats >= 2
            curve.append({"threshold": th, "consistency_rule": rule, "booked": float(booked.mean()),
                          "wrong_among_booked": float((booked & ~r.both_ok).sum() / max(booked.sum(), 1)),
                          "booked_n": int(booked.sum()), "wrong_n": int((booked & ~r.both_ok).sum())})
    return {"receipts": int(len(r)), "date_acc": float(r.date_ok.mean()), "total_acc": float(r.total_ok.mean()),
            "both_acc": float(r.both_ok.mean()), "word_recall": float(r.word_recall.mean()),
            "curve": curve}


def plot_routing(pol: pd.DataFrame, sro: dict | None):
    fig, axes = plt.subplots(1, 2 if sro else 1, figsize=(11 if sro else 6, 3.9))
    axes = np.atleast_1d(axes)
    a = axes[0]
    cols = [GREY, ORANGE, GREEN]
    for (i, r), c in zip(pol.iterrows(), cols):
        a.scatter(r.silent_error_rate * 100, r.booked * 100, s=70, color=c, zorder=3)
        a.annotate(f"{r.policy}\n{r.booked_n} booked, {r.silent_errors} wrong", (r.silent_error_rate * 100, r.booked * 100),
                   xytext=(8, -4 if i != 1 else 6), textcoords="offset points", fontsize=7)
    a.set_xlabel("wrong among automatically booked documents (%)")
    a.set_ylabel("booked without a person (%)")
    a.set_xlim(-2, max(pol.silent_error_rate.max() * 100 * 1.6, 10))
    a.set_ylim(0, 100)
    a.set_title("300 synthetic inspection reports (after the 100-report pilot)", loc="left", fontsize=9)
    if sro:
        b = axes[1]
        c = pd.DataFrame(sro["curve"])
        for rule, col, lab in [(False, ORANGE, "confidence threshold only"), (True, GREEN, "+ total appears twice")]:
            s = c[c.consistency_rule == rule]
            b.plot(s.wrong_among_booked * 100, s.booked * 100, "o-", color=col, label=lab, ms=4)
            for _, row in s.iterrows():
                if row.threshold in (0, 80, 95):
                    b.annotate(f"≥{row.threshold:.0f}", (row.wrong_among_booked * 100, row.booked * 100), fontsize=6.5,
                               xytext=(4, 3), textcoords="offset points")
        b.set_xlabel("wrong among automatically booked receipts (%)")
        b.set_ylabel("booked without a person (%)")
        b.set_title(f"{sro['receipts']} real scanned receipts (SROIE): date + total", loc="left", fontsize=9)
        b.legend(fontsize=7, frameon=False)
    fig.tight_layout()
    fig.savefig(FIG / "routing.png")
    plt.close(fig)


def plot_extraction(tabs):
    q = tabs["quality"].reindex(QUAL)
    lay = tabs["layout"]
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 3.4))
    x = np.arange(len(q))
    a.bar(x - 0.2, q.field_acc * 100, 0.4, color=BLUE, label="header fields")
    a.bar(x + 0.2, q.row_acc * 100, 0.4, color=ORANGE, label="table rows (values + result)")
    a.set_xticks(x, ["born-digital", "clean scan\n300 dpi", "degraded scan\n200 dpi", "bad scan\n150 dpi"])
    a.set_ylim(0, 100)
    a.set_ylabel("correct (%)")
    a.legend(fontsize=7, frameon=False, loc="lower left")
    a.set_title("By input quality (layouts A-C)", loc="left", fontsize=9)
    x = np.arange(len(lay))
    b.bar(x - 0.2, lay.field_acc * 100, 0.4, color=BLUE)
    b.bar(x + 0.2, lay.row_acc * 100, 0.4, color=ORANGE)
    b.set_xticks(x, [{"A": "A (EN grid)", "B": "B (German)", "C": "C (EN list)", "D": "D (new format,\nnot designed for)"}[k]
                     for k in lay.index])
    b.set_ylim(0, 100)
    b.set_title("By supplier layout (all qualities)", loc="left", fontsize=9)
    fig.tight_layout()
    fig.savefig(FIG / "extraction.png")
    plt.close(fig)


def main():
    FIG.mkdir(parents=True, exist_ok=True)
    df, wf = run_workflow()
    tabs = extraction_tables(df)
    test = df[~df.pilot]
    pol = routing_policies(test)
    pol_all = routing_policies(df)
    catch = catch_rates(test)
    ground = grounding_eval(df)
    aud = audit_eval(wf)
    sro = sroie_eval()
    queues = df.status.value_counts().to_dict()
    codes = Counter(c for cs in df.codes for c in cs)
    res = {"documents": int(len(df)), "queues": queues, "exception_counts": dict(codes.most_common()),
           "extraction": {k: v.reset_index().to_dict("records") if isinstance(v, pd.DataFrame) else v.to_dict()
                          for k, v in tabs.items()},
           "routing": pol.to_dict("records"), "routing_all_400": pol_all.to_dict("records"),
           "test_documents": int(len(test)), "catch": catch.to_dict("records"), "grounding": ground.to_dict("records"),
           "audit": aud, "sroie": sro,
           "stp_by_quality": df.groupby("quality").status.apply(lambda s: float((s == "booked").mean())).to_dict(),
           "stp_clean_docs": float((df[df.clean].status == "booked").mean())}
    (REPORTS / "evaluation.json").write_text(json.dumps(res, indent=1, default=float), encoding="utf-8")
    df.drop(columns=["summary", "canonical", "characteristics", "field_hits", "canon_hits"]).to_csv(
        REPORTS / "documents.csv", index=False)
    plot_routing(pol, sro)
    plot_extraction(tabs)
    print(tabs["quality"], tabs["layout"], tabs["field"], sep="\n")
    print(pol.to_string())
    print(catch.to_string())
    print(ground.to_string())
    print(queues, aud)
    if sro:
        print({k: v for k, v in sro.items() if k != "curve"})


if __name__ == "__main__":
    main()
