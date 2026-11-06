"""Cache OCR output as JSON (words, boxes, confidences), so the evaluation can be re-run without re-OCR.

    python -m qra.cache            # data/cache/<doc>.json for every document in data/docs (2 processes)
"""
from __future__ import annotations

import json
import sys
from multiprocessing import Pool
from pathlib import Path

from .ocr import Page, Word, read
from .policy import ROOT

CACHE = ROOT / "data" / "cache"


def _one(pdf: str) -> str:
    out = CACHE / (Path(pdf).stem + ".json")
    if out.exists():
        return out.name
    p = read(pdf)
    out.write_text(json.dumps({"source": p.source, "width": p.width, "height": p.height, "skew": p.skew_deg,
                               "words": [[w.text, round(w.x0, 2), round(w.y0, 2), round(w.x1, 2), round(w.y1, 2), w.conf]
                                         for w in p.words]}))
    return out.name


def cached_read(pdf: str | Path) -> Page:
    f = CACHE / (Path(pdf).stem + ".json")
    if not f.exists():
        _one(str(pdf))
    j = json.loads(f.read_text())
    return Page([Word(*w) for w in j["words"]], j["width"], j["height"], j["source"], j["skew"])


def main(folder: str = str(ROOT / "data" / "docs")):
    CACHE.mkdir(parents=True, exist_ok=True)
    pdfs = sorted(str(p) for p in Path(folder).glob("*.pdf"))
    with Pool(2) as pool:
        for i, _ in enumerate(pool.imap_unordered(_one, pdfs), 1):
            if i % 50 == 0:
                print(i, "/", len(pdfs), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
