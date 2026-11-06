"""Synthetic incoming-inspection reports, with ground truth.

    python -m qra.docgen            # master data -> data/master/, 400 reports -> data/docs/ (seed 11)

Suppliers send inspection reports for every lot in their own format. The generator mimics that:

* four layouts: A (English grid), B (German, decimal commas, i.O./n.i.O.), C (English key: value list,
  tolerance as "+0.05/-0.02"), and D, a held-out format with different labels and columns that the extractor was
  never written for
* four input qualities: born-digital PDF (text layer), clean 300 dpi scan, degraded scan (200 dpi, skew, noise,
  blur, JPEG), and bad scan (150 dpi, more skew, low contrast)
* realistic content: measurements drawn around the nominal with a per-supplier capability, attribute
  characteristics, NOK lots with remarks
* injected document errors that a careful clerk should catch: a result marked OK although the value is out of
  tolerance, a sample too small for the lot size (ISO 2859-1), an outdated drawing revision, a missing field, a lot
  accepted despite a NOK characteristic, a resubmitted report number, a part the supplier isn't approved for

Every report comes with a JSON file holding the true field values and the injected errors, which is what the
evaluation scores against. Company and person names are invented.
"""
from __future__ import annotations

import io
import json
import shutil
from datetime import date, timedelta
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from .policy import ROOT, load

MASTER = ROOT / "data" / "master"
DOCS = ROOT / "data" / "docs"
W, H = A4

SUPPLIERS = [  # number, name, capability (Cpk-like: higher = tighter process); Ferro Lusitana is the weak one
    ("100231", "Hessler Präzisionsteile GmbH", 1.9), ("100457", "Brandt Kunststofftechnik AG", 1.5),
    ("100892", "Novak Metal Components s.r.o.", 1.25), ("101104", "Lindqvist Fasteners AB", 1.7),
    ("101377", "Ferro Lusitana Lda.", 1.0), ("101920", "Kowalski Odlewnia Sp. z o.o.", 1.35),
    ("102215", "Arnaud Mécanique SAS", 1.6), ("102688", "Steinbach Federn GmbH", 1.45),
]
PART_TYPES = [  # name, [(characteristic, nominal, +tol, -tol, unit, critical)], attributes
    ("Bearing bush", [("Outer diameter", 22.00, 0.021, 0.0, "mm", True), ("Inner diameter", 16.00, 0.018, 0.0, "mm", True),
                      ("Length", 18.00, 0.10, 0.10, "mm", False), ("Chamfer", 0.50, 0.10, 0.10, "mm", False)],
     ["Surface free of scratches"]),
    ("Spring clip", [("Free length", 34.50, 0.30, 0.30, "mm", True), ("Wire diameter", 1.20, 0.02, 0.02, "mm", False),
                     ("Spring force at 25 mm", 48.0, 4.0, 4.0, "N", True)], ["No cracks", "Coating complete"]),
    ("Housing cover", [("Flatness", 0.10, 0.0, 0.10, "mm", False), ("Hole distance", 45.00, 0.05, 0.05, "mm", True),
                       ("Wall thickness", 2.50, 0.15, 0.15, "mm", False), ("Hole diameter", 6.40, 0.10, 0.0, "mm", True),
                       ("Overall height", 31.20, 0.20, 0.20, "mm", False)], ["No burr", "Colour as master sample"]),
    ("Shaft", [("Diameter bearing seat", 12.00, 0.0, 0.011, "mm", True), ("Total length", 140.00, 0.20, 0.20, "mm", False),
               ("Runout", 0.03, 0.0, 0.03, "mm", True), ("Surface roughness Ra", 0.40, 0.0, 0.40, "µm", False),
               ("Groove width", 1.10, 0.06, 0.0, "mm", False), ("Hardness", 58.0, 4.0, 0.0, "HRC", True)], []),
    ("Bracket", [("Bend angle", 90.0, 1.0, 1.0, "°", False), ("Slot width", 8.20, 0.15, 0.0, "mm", True),
                 ("Sheet thickness", 3.00, 0.12, 0.12, "mm", False), ("Hole position X", 25.00, 0.10, 0.10, "mm", True)],
     ["No burr"]),
    ("Gasket", [("Thickness", 1.50, 0.08, 0.08, "mm", True), ("Shore hardness", 70.0, 5.0, 5.0, "Shore A", False),
                ("Inner diameter", 38.00, 0.30, 0.30, "mm", False)], ["No flash", "Surface free of pores"]),
]
INSPECTORS = ["J. Becker", "M. Novak", "A. Silva", "K. Lindqvist", "P. Kowalski", "S. Arnaud", "T. Weber", "L. Moreau",
              "D. Horvat", "E. Nilsson", "R. Santos", "F. Wolf"]
REMARKS_NOK = {
    "No burr": "Burr on edge B, {n} of {s} parts affected.", "Surface free of scratches": "Scratches on outer surface, {n} of {s} parts.",
    "No cracks": "Crack at bend radius found on {n} of {s} parts.", "Coating complete": "Coating missing at hook end on {n} parts.",
    "Colour as master sample": "Colour deviates from master sample.", "No flash": "Flash at parting line on {n} of {s} parts.",
    "Surface free of pores": "Pores on sealing surface, {n} parts.",
}
ERROR_RATES = {"result_wrong": 0.04, "sample_too_small": 0.04, "outdated_revision": 0.03, "missing_field": 0.04,
               "decision_inconsistent": 0.03, "duplicate_report": 0.02, "part_not_from_supplier": 0.02}
QUALITY_MIX = [("digital", 0.30), ("scan_clean", 0.30), ("scan_degraded", 0.30), ("scan_bad", 0.10)]


# ------------------------------------------------------------------------------------------------ master data ---
def build_master(rng) -> dict:
    MASTER.mkdir(parents=True, exist_ok=True)
    parts, chars, sources = [], [], []
    k = 0
    for ti, (pname, dims, attrs) in enumerate(PART_TYPES):
        for variant in range(3):
            k += 1
            pno = f"{['4A', '5B', '7C'][variant]}{(ti + 1) * 1000 + variant * 37 + 211:05d}-{variant + 1:02d}"
            scale = [1.0, 1.25, 0.8][variant]
            rev = "ABCDEFG"[int(rng.integers(1, 5))]
            parts.append({"part_no": pno, "part_name": f"{pname} {['', 'L', 'S'][variant]}".strip(), "current_rev": rev})
            for ci, (cname, nom, ut, lt, unit, crit) in enumerate(dims, 1):
                f = scale if unit == "mm" and nom > 1 else 1.0
                chars.append({"part_no": pno, "char_no": ci, "characteristic": cname, "nominal": round(nom * f, 2),
                              "upper_tol": ut, "lower_tol": lt, "unit": unit, "critical": crit, "type": "variable"})
            for ai, a in enumerate(attrs, len(dims) + 1):
                chars.append({"part_no": pno, "char_no": ai, "characteristic": a, "nominal": None, "upper_tol": None,
                              "lower_tol": None, "unit": "", "critical": False, "type": "attribute"})
            for s in rng.choice(len(SUPPLIERS), size=2, replace=False):
                sources.append({"part_no": pno, "supplier_no": SUPPLIERS[s][0]})
    sup = [{"supplier_no": n, "supplier_name": nm, "capability": c} for n, nm, c in SUPPLIERS]
    import csv

    for name, rows in [("suppliers", sup), ("parts", parts), ("characteristics", chars), ("approved_sources", sources)]:
        with open(MASTER / f"{name}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    return {"suppliers": sup, "parts": parts, "chars": chars, "sources": sources}


# ------------------------------------------------------------------------------------------------ content -------
def iso_sample(lot: int) -> int:
    for ub, _, n in load()["validation"]["iso2859_level_II"]:
        if lot <= ub:
            return n
    return 1250


def fmt(x: float, nd: int, german: bool) -> str:
    s = f"{x:.{nd}f}"
    return s.replace(".", ",") if german else s


def _nd(v):
    return 3 if v and abs(v) < 0.1 else 2 if v is not None and (abs(v) < 10 or v != int(v)) else 1


def make_report(i: int, rng, m: dict, received: date, used_report_nos: list) -> dict:
    src = m["sources"][int(rng.integers(len(m["sources"])))]
    sup = next(s for s in m["suppliers"] if s["supplier_no"] == src["supplier_no"])
    part = next(p for p in m["parts"] if p["part_no"] == src["part_no"])
    errors = [e for e, p in ERROR_RATES.items() if rng.random() < p]
    if "part_not_from_supplier" in errors:  # a part this supplier isn't approved for
        approved = {s["part_no"] for s in m["sources"] if s["supplier_no"] == sup["supplier_no"]}
        others = [p for p in m["parts"] if p["part_no"] not in approved]
        part = others[int(rng.integers(len(others)))]
    chars = [c for c in m["chars"] if c["part_no"] == part["part_no"]]
    lot = int(rng.choice([50, 80, 120, 200, 250, 400, 500, 800, 1000, 1500, 2000, 3000, 5000, 8000]))
    sample = iso_sample(lot)
    if "sample_too_small" in errors:
        sample = max(2, int(sample * rng.uniform(0.3, 0.7)))
    insp_date = received - timedelta(days=int(rng.integers(0, 6)))
    rev = part["current_rev"]
    if "outdated_revision" in errors:
        rev = "ABCDEFG"[max(0, "ABCDEFG".index(rev) - 1)]
    cap = sup["capability"]
    rows, any_nok = [], False
    for c in chars:
        if c["type"] == "variable":
            nom, ut, lt = c["nominal"], c["upper_tol"], c["lower_tol"]
            centre = nom + (ut - lt) / 2
            half = max((ut + lt) / 2, 1e-6)
            sd = half / (3 * cap)
            vals = rng.normal(centre + rng.normal(0, 0.3 * sd), sd, size=min(sample, 50))
            lo, hi = float(vals.min()), float(vals.max())
            nd = max(_nd(nom), 3 if half < 0.05 else 2)
            lo, hi = round(lo, nd), round(hi, nd)
            ok = (nom - lt - 1e-9 <= lo) and (hi <= nom + ut + 1e-9)
            rows.append({**c, "min": lo, "max": hi, "nd": nd, "true_ok": ok, "stated_ok": ok})
        else:
            ok = rng.random() > 0.03 * max(0.0, 2 - cap) ** 2
            rows.append({**c, "min": None, "max": None, "nd": 0, "true_ok": ok, "stated_ok": ok})
        any_nok |= not rows[-1]["true_ok"]
    if "result_wrong" in errors:
        bad = [r for r in rows if r["type"] == "variable"]
        r = bad[int(rng.integers(len(bad)))]
        span = r["upper_tol"] + r["lower_tol"]
        r["max"] = round(r["nominal"] + r["upper_tol"] + max(span * rng.uniform(0.1, 0.4), 10 ** -r["nd"]), r["nd"])
        r["true_ok"], r["stated_ok"] = False, True       # supplier says OK, value says no
        any_nok = True
    nok_rows = [r for r in rows if not r["stated_ok"]]
    if nok_rows:
        decision = "conditional" if rng.random() < 0.3 else "reject"
    else:
        decision = "accept"
    deviation = f"DEV-{received.year}-{int(rng.integers(100, 999))}" if decision == "conditional" else ""
    if "decision_inconsistent" in errors:
        if not nok_rows:   # make one attribute NOK but keep "accept"
            r = rows[-1]
            r["true_ok"] = r["stated_ok"] = False
            any_nok = True
        decision, deviation = "accept", ""
    remarks = []
    for r in rows:
        if not r["stated_ok"] and r["type"] == "attribute":
            remarks.append(REMARKS_NOK.get(r["characteristic"], "Defect found on {n} parts.").format(
                n=int(rng.integers(1, 4)), s=sample))
        elif not r["stated_ok"]:
            remarks.append(f"{r['characteristic']} out of tolerance.")
    if decision == "conditional":
        remarks.append(f"Released under deviation {deviation}, 100% sorting at supplier.")
    report_no = f"{sup['supplier_no'][-3:]}-{received.strftime('%y%m')}-{int(rng.integers(1000, 9999))}"
    if "duplicate_report" in errors and used_report_nos:
        report_no = used_report_nos[int(rng.integers(len(used_report_nos)))]
    used_report_nos.append(report_no)
    fields = {"report_no": report_no, "supplier_name": sup["supplier_name"], "supplier_no": sup["supplier_no"],
              "part_no": part["part_no"], "part_name": part["part_name"], "drawing_rev": rev,
              "po_no": f"45{int(rng.integers(10**7, 10**8 - 1))}", "lot_no": f"L{int(rng.integers(10**5, 10**6 - 1))}",
              "lot_size": lot, "sample_size": sample, "inspection_date": insp_date.isoformat(),
              "inspector": INSPECTORS[int(rng.integers(len(INSPECTORS)))], "decision": decision,
              "deviation_no": deviation, "remarks": " ".join(remarks)}
    if "missing_field" in errors:
        fields[str(rng.choice(["po_no", "inspector", "lot_no", "sample_size"]))] = None
    return {"doc_id": f"IR-{i:04d}", "received": received.isoformat(), "fields": fields,
            "rows": [{k: r[k] for k in ("char_no", "characteristic", "nominal", "upper_tol", "lower_tol", "unit",
                                         "type", "min", "max", "nd", "true_ok", "stated_ok")} for r in rows],
            "errors": errors, "true_nok": any_nok}


# ------------------------------------------------------------------------------------------------ rendering -----
LAYOUTS = {
    "A": {"lang": "en", "title": "INCOMING INSPECTION REPORT"},
    "B": {"lang": "de", "title": "WARENEINGANGSPRÜFBERICHT"},
    "C": {"lang": "en", "title": "Inspection Report - Goods Receipt"},
    "D": {"lang": "en", "title": "QUALITY CERTIFICATE / LOT INSPECTION"},
}
LBL = {
    "A": {"report_no": "Report No.", "supplier_name": "Supplier", "supplier_no": "Supplier No.", "part_no": "Part No.",
          "part_name": "Part Name", "drawing_rev": "Drawing Rev.", "po_no": "PO No.", "lot_no": "Lot No.",
          "lot_size": "Lot Size", "sample_size": "Sample Size", "inspection_date": "Inspection Date",
          "inspector": "Inspector", "decision": "Lot Decision", "deviation_no": "Deviation No.", "remarks": "Remarks"},
    "B": {"report_no": "Prüfbericht Nr.", "supplier_name": "Lieferant", "supplier_no": "Lieferantennr.",
          "part_no": "Sachnummer", "part_name": "Benennung", "drawing_rev": "Zeichnungsindex", "po_no": "Bestellnr.",
          "lot_no": "Charge", "lot_size": "Losgröße", "sample_size": "Stichprobe", "inspection_date": "Prüfdatum",
          "inspector": "Prüfer", "decision": "Entscheid", "deviation_no": "Sonderfreigabe Nr.", "remarks": "Bemerkungen"},
    "C": {"report_no": "Report Number", "supplier_name": "Supplier", "supplier_no": "Supplier Number",
          "part_no": "Part Number", "part_name": "Description", "drawing_rev": "Drawing Revision",
          "po_no": "Purchase Order", "lot_no": "Lot", "lot_size": "Quantity", "sample_size": "Sample",
          "inspection_date": "Date", "inspector": "Inspected by", "decision": "Decision", "deviation_no": "Deviation",
          "remarks": "Findings"},
    "D": {"report_no": "Certificate ID", "supplier_name": "Vendor", "supplier_no": "Vendor Code", "part_no": "Item No.",
          "part_name": "Item", "drawing_rev": "Dwg Issue", "po_no": "Customer Order", "lot_no": "Batch",
          "lot_size": "Delivered Qty", "sample_size": "Qty Checked", "inspection_date": "Checked On",
          "inspector": "Checked By", "decision": "Disposition", "deviation_no": "Concession", "remarks": "Notes"},
}
DECISION_TEXT = {"en": {"accept": "ACCEPTED", "reject": "REJECTED", "conditional": "CONDITIONAL RELEASE"},
                 "de": {"accept": "FREIGABE", "reject": "SPERRUNG", "conditional": "SONDERFREIGABE"}}
RESULT_TEXT = {"en": ("OK", "NOK"), "de": ("i.O.", "n.i.O."), "D": ("PASS", "FAIL")}


def _value(f, k, lang):
    v = f.get(k)
    if v is None:
        return ""
    if k == "inspection_date":
        d = date.fromisoformat(v)
        return d.strftime("%d.%m.%Y") if lang == "de" else d.strftime("%d/%m/%Y") if lang == "C" else v
    if k == "decision":
        return DECISION_TEXT["de" if lang == "de" else "en"][v]
    return str(v)


def render_pdf(rep: dict, layout: str, path: Path):
    L, lab = LAYOUTS[layout], LBL[layout]
    de = L["lang"] == "de"
    f = rep["fields"]
    c = canvas.Canvas(str(path), pagesize=A4)
    c.setTitle(rep["fields"]["report_no"])
    y = H - 50
    c.setFont("Helvetica-Bold", 15)
    c.drawString(40, y, L["title"])
    c.setFont("Helvetica", 8)
    c.drawRightString(W - 40, y, f["supplier_name"])
    y -= 30
    keys = ["report_no", "supplier_name", "supplier_no", "part_no", "part_name", "drawing_rev", "po_no", "lot_no",
            "lot_size", "sample_size", "inspection_date", "inspector"]
    if layout in ("A", "B", "D"):          # two-column grid of boxed fields
        c.setFont("Helvetica", 9.5)
        for i, k in enumerate(keys):
            col, row = i % 2, i // 2
            x0, y0 = 40 + col * 262, y - row * 22
            c.rect(x0, y0 - 6, 255, 20, stroke=1, fill=0)
            c.setFont("Helvetica-Bold", 9.5)
            c.drawString(x0 + 5, y0, lab[k] + ":")
            c.setFont("Helvetica", 9.5)
            c.drawString(x0 + 112, y0, _value(f, k, "de" if de else layout))
        y -= 6 * 22 + 18
    else:                                  # C: plain key: value list
        c.setFont("Helvetica", 10)
        for k in keys:
            c.drawString(40, y, f"{lab[k]}: {_value(f, k, 'C')}")
            y -= 15
        y -= 10
    # table
    if layout == "A":
        cols = [("No.", 30), ("Characteristic", 160), ("Nominal", 60), ("Upper Tol", 55), ("Lower Tol", 55),
                ("Min", 55), ("Max", 55), ("Result", 45)]
    elif layout == "B":
        cols = [("Nr", 30), ("Merkmal", 150), ("Nennmaß", 60), ("OT", 55), ("UT", 55), ("Ist min", 55),
                ("Ist max", 55), ("Bewertung", 55)]
    elif layout == "C":
        cols = [("#", 25), ("Characteristic", 170), ("Nominal", 65), ("Tolerance", 85), ("Measured", 75), ("Result", 60)]
    else:
        cols = [("Pos", 30), ("Feature", 170), ("Specification", 120), ("Actual", 80), ("Status", 60)]
    x = 40
    c.setFont("Helvetica-Bold", 9)
    c.setFillGray(0.88)
    c.rect(40, y - 5, sum(w for _, w in cols), 17, stroke=1, fill=1)
    c.setFillGray(0)
    for name, w in cols:
        c.drawString(x + 3, y, name)
        x += w
    y -= 17
    c.setFont("Helvetica", 9)
    rt = RESULT_TEXT["D"] if layout == "D" else RESULT_TEXT["de" if de else "en"]
    for r in rep["rows"]:
        nd = r["nd"]
        res = rt[0] if r["stated_ok"] else rt[1]
        if r["type"] == "variable":
            nom = fmt(r["nominal"], nd, de)
            ut, lt = fmt(r["upper_tol"], nd, de), fmt(r["lower_tol"], nd, de)
            mn, mx = fmt(r["min"], nd, de), fmt(r["max"], nd, de)
            worst = r["max"] if abs(r["max"] - r["nominal"]) >= abs(r["min"] - r["nominal"]) else r["min"]
            if layout in ("A", "B"):
                cells = [str(r["char_no"]), r["characteristic"], nom, ut, lt, mn, mx, res]
            elif layout == "C":
                cells = [str(r["char_no"]), r["characteristic"], nom, f"+{ut}/-{lt}", fmt(worst, nd, False), res]
            else:
                cells = [str(r["char_no"]), r["characteristic"], f"{nom} +{ut}/-{lt} {r['unit']}", fmt(worst, nd, False), res]
        else:
            vis = "visuell" if de else "visual"
            if layout in ("A", "B"):
                cells = [str(r["char_no"]), r["characteristic"], vis, "", "", "", "", res]
            elif layout == "C":
                cells = [str(r["char_no"]), r["characteristic"], vis, "", "", res]
            else:
                cells = [str(r["char_no"]), r["characteristic"], vis, "", res]
        x = 40
        c.rect(40, y - 5, sum(w for _, w in cols), 16, stroke=1, fill=0)
        for (_name, w), val in zip(cols, cells):
            c.drawString(x + 3, y, val)
            x += w
        y -= 16
    y -= 16
    c.setFont("Helvetica-Bold", 10)
    c.drawString(40, y, f"{lab['decision']}: {_value(f, 'decision', 'de' if de else 'en')}")
    if f.get("deviation_no"):
        c.drawString(300, y, f"{lab['deviation_no']}: {f['deviation_no']}")
    y -= 20
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(40, y, lab["remarks"] + ":")
    c.setFont("Helvetica", 9.5)
    text = f.get("remarks") or ("keine" if de else "none")
    line, yy = "", y
    for word in text.split():
        if c.stringWidth(line + " " + word, "Helvetica", 9.5) > 420:
            c.drawString(112, yy, line)
            yy -= 13
            line = word
        else:
            line = (line + " " + word).strip()
    c.drawString(112, yy, line)
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(40, 50, ("Unterschrift Prüfer / Datum" if de else "Signature inspector / date") + " ________________________")
    c.drawRightString(W - 40, 50, "Form QS-07 rev. 3" if layout != "D" else "QC-CERT-2")
    c.showPage()
    c.save()


def degrade(pdf: Path, quality: str, rng) -> None:
    """Turn the born-digital PDF into an image-only 'scan' of the given quality (in place)."""
    if quality == "digital":
        return
    import subprocess
    import tempfile

    dpi = {"scan_clean": 300, "scan_degraded": 200, "scan_bad": 150}[quality]
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", str(dpi), "-gray", "-png", "-singlefile", str(pdf), f"{td}/p"], check=True)
        im = Image.open(f"{td}/p.png").convert("L")
    if quality != "scan_clean":
        angle = rng.uniform(-1.5, 1.5) if quality == "scan_degraded" else rng.uniform(-3.5, 3.5)
        im = im.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=255)
        a = np.asarray(im, dtype=np.float32)
        if quality == "scan_bad":
            a = 70 + a * 0.62                      # low contrast, grey paper
        a += rng.normal(0, 9 if quality == "scan_degraded" else 16, a.shape)
        im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.6 if quality == "scan_degraded" else 0.9))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=55 if quality == "scan_degraded" else 35)
        im = Image.open(buf).convert("L")
    else:
        a = np.asarray(im, dtype=np.float32) + rng.normal(0, 3, im.size[::-1])
        im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))
    im.save(pdf, "PDF", resolution=dpi)


def generate(n: int = 400, seed: int = 11, start: date = date(2026, 7, 6)) -> list[dict]:
    rng = np.random.default_rng(seed)
    m = build_master(rng)
    if DOCS.exists():
        shutil.rmtree(DOCS)
    DOCS.mkdir(parents=True)
    used, out = [], []
    for i in range(1, n + 1):
        received = start + timedelta(days=int(i * 115 / n))      # about 16 weeks of deliveries
        rep = make_report(i, rng, m, received, used)
        # layouts per supplier (each supplier has its own format); D only for the newest supplier
        sup_idx = [s[0] for s in SUPPLIERS].index(rep["fields"]["supplier_no"])
        layout = "ABCABCAD"[sup_idx]
        q = rng.choice([q for q, _ in QUALITY_MIX], p=[p for _, p in QUALITY_MIX])
        rep.update(layout=layout, quality=str(q), file=f"{rep['doc_id']}.pdf")
        render_pdf(rep, layout, DOCS / rep["file"])
        degrade(DOCS / rep["file"], q, rng)
        (DOCS / f"{rep['doc_id']}.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
        out.append(rep)
    return out


def main():
    reps = generate()
    from collections import Counter
    print(len(reps), "reports ->", DOCS)
    print(Counter(r["layout"] for r in reps), Counter(r["quality"] for r in reps))
    print(Counter(e for r in reps for e in r["errors"]), "NOK lots:", sum(r["true_nok"] for r in reps))


if __name__ == "__main__":
    main()
