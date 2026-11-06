"""Real-scan check on ICDAR 2019 SROIE: 626 scanned receipts with ground-truth key fields.

    python scripts/download_sroie.py && python -m qra.sroie

Receipts aren't inspection reports, but they're real scans from real printers and scanners: crumpled paper, faded
thermal print, skew, stamps. The synthetic reports test the extraction logic; SROIE tests whether the OCR layer
and the confidence-based routing hold up on real paper. The question is the same one the inspection pipeline
answers: if documents are booked automatically when the extracted fields are confident and consistent, how many
are booked, and how many of those are wrong?

Extraction here uses the same OCR (Tesseract, same preprocessing) and the same kind of label-driven rules: the date
is the first date-shaped token, the total is the amount next to a "total" label; the consistency check asks that
the total amount appears at least twice on the receipt (total + cash/paid/card lines), which is the receipt
equivalent of recomputing OK/NOK from the measured values.
"""
from __future__ import annotations

import json
import re
from datetime import date
from multiprocessing import Pool

import numpy as np

from .ocr import Page, Word, ocr_image
from .policy import ROOT

DATA = ROOT / "data" / "raw" / "sroie"
CACHE = ROOT / "data" / "cache_sroie"
DEV = 40        # the first 40 receipts were used to choose the OCR settings; results are reported on the rest
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"], 1)}
TOTAL_LABELS = re.compile(r"^(grand|nett?|rounded|round|total|amount|amt|jumlah)", re.I)
TOTAL_EXCLUDE = re.compile(r"(sub|qty|quantity|tax|gst|item|disc|saving|excl|change|tendered)", re.I)
AMOUNT = re.compile(r"^(?:rm|\$)?(\d{1,5}[.,]\d{2})$", re.I)


def parse_any_date(t: str):
    t = t.strip().lower()
    m = re.search(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", t)
    if m:
        d, mo, y = map(int, m.groups())
        y += 2000 if y < 100 else 0
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    m = re.search(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})", t)
    if m:
        y, mo, d = map(int, m.groups())
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})[\s\-]*([a-z]{3})[a-z]*[\s\-,]*(\d{2,4})", t)
    if m and m.group(2) in MONTHS:
        d, y = int(m.group(1)), int(m.group(3))
        y += 2000 if y < 100 else 0
        try:
            return date(y, MONTHS[m.group(2)], d)
        except ValueError:
            return None
    return None


def amount(t: str):
    m = AMOUNT.match(t.replace(" ", ""))
    return float(m.group(1).replace(",", ".")) if m else None


def _lines(words):
    from .extract import lines
    return lines(words)


def extract_receipt(page: Page) -> dict:
    lns = _lines(page.words)
    out = {"date": None, "date_conf": 0.0, "total": None, "total_conf": 0.0, "total_repeats": 0}
    for line in lns:                                    # date: first date-shaped token(s) on the page
        for k in range(len(line)):
            for span in (1, 3):
                ws = line[k:k + span]
                d = parse_any_date(" ".join(w.text for w in ws))
                if d and 2000 <= d.year <= 2030:
                    out["date"], out["date_conf"] = d, min(w.conf for w in ws)
                    break
            if out["date"]:
                break
        if out["date"]:
            break
    cands = []                                          # total: amount right of a total label, lowest line wins ties
    for li, line in enumerate(lns):
        lab = [i for i, w in enumerate(line) if TOTAL_LABELS.match(w.text) and not
               any(TOTAL_EXCLUDE.search(x.text) for x in line[max(0, i - 1):i + 3])]
        if not lab:
            continue
        for w in line[lab[0] + 1:]:
            a = amount(w.text)
            if a is not None:
                score = 2 if re.match(r"^(grand|nett?|rounded)", line[lab[0]].text, re.I) else 1
                cands.append((score, a, w.conf, li))
    if cands:
        best = max(cands, key=lambda c: (c[0], c[1]))
        out["total"], out["total_conf"] = best[1], best[2]
        out["total_repeats"] = sum(1 for w in page.words if amount(w.text) == best[1])
    return out


def gt(i: str) -> dict:
    k = json.loads((DATA / "key" / f"{i}.json").read_text(encoding="utf-8"))
    tot = None
    try:
        tot = float(re.sub(r"[^\d.]", "", k.get("total", "")))
    except ValueError:
        pass
    return {"date": parse_any_date(k.get("date", "")), "total": tot}


def gt_words(i: str) -> list[str]:
    toks = []
    for line in (DATA / "box" / f"{i}.csv").read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split(",", 8)
        if len(parts) == 9:
            toks += parts[8].split()
    return toks


def _ocr_one(i: str) -> str:
    out = CACHE / f"{i}.json"
    if out.exists():
        return i
    from PIL import Image
    im = Image.open(DATA / "img" / f"{i}.jpg").convert("L")
    if im.width < 1000:                                # small scans: upsample for Tesseract (wants ~30 px x-height)
        f = 1000 / im.width
        im = im.resize((int(im.width * f), int(im.height * f)), Image.BICUBIC)
    p = ocr_image(im, lang="eng", psm=6, preprocess=False)   # chosen on the 40 dev receipts, see DEV
    out.write_text(json.dumps({"words": [[w.text, w.x0, w.y0, w.x1, w.y1, w.conf] for w in p.words]}))
    return i


def load_page(i: str) -> Page:
    j = json.loads((CACHE / f"{i}.json").read_text())
    return Page([Word(*w) for w in j["words"]], 0, 0, "ocr")


def ids() -> list[str]:
    return sorted(p.stem for p in (DATA / "img").glob("*.jpg") if (DATA / "key" / f"{p.stem}.json").exists())


def run(workers: int = 2) -> list[dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    todo = ids()
    with Pool(workers) as pool:
        list(pool.imap_unordered(_ocr_one, todo))
    rows = []
    for i in todo:
        page = load_page(i)
        g, e = gt(i), extract_receipt(page)
        gw = {w.lower() for w in gt_words(i)}
        ow = {w.text.lower() for w in page.words}
        rows.append({"id": i, "dev": todo.index(i) < DEV, "date_ok": e["date"] is not None and e["date"] == g["date"],
                     "total_ok": e["total"] is not None and g["total"] is not None and abs(e["total"] - g["total"]) < 0.005,
                     "date_found": e["date"] is not None, "total_found": e["total"] is not None,
                     "date_conf": e["date_conf"], "total_conf": e["total_conf"], "total_repeats": e["total_repeats"],
                     "page_conf": float(np.mean([w.conf for w in page.words])) if page.words else 0.0,
                     "word_recall": len(gw & ow) / max(len(gw), 1)})
    return rows


def main():
    import pandas as pd

    rows = pd.DataFrame(run())
    out = ROOT / "reports" / "sroie_rows.csv"
    rows.to_csv(out, index=False)
    print(len(rows), "receipts", rows[["date_ok", "total_ok", "date_found", "total_found", "word_recall"]].mean().round(3).to_dict())


if __name__ == "__main__":
    main()
