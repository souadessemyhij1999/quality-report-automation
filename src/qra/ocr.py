"""Read a document into positioned words with confidences.

Born-digital PDFs are read from their text layer (confidence 100). Image-only PDFs and images go through
Tesseract 5 (eng+deu, LSTM "fast" models) after deskewing and light clean-up. Coordinates are returned in a common
frame: x, y in points from the top-left of the page, so the extractor doesn't care where a word came from.

In the Microsoft build this step is AI Builder's document processing or Azure AI Document Intelligence, which return
the same thing (words, boxes, confidences); see power-platform/README.md.
"""
from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image

from .policy import ROOT

TESSDATA = ROOT / "data" / "tessdata"


@dataclass
class Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2


@dataclass
class Page:
    words: list[Word]
    width: float
    height: float
    source: str                     # "text_layer" or "ocr"
    skew_deg: float = 0.0
    image: Image.Image | None = field(default=None, repr=False)

    @property
    def mean_conf(self) -> float:
        ws = [w.conf for w in self.words if w.text.strip()]
        return float(np.mean(ws)) if ws else 0.0


def _text_layer(pdf: Path) -> Page | None:
    import pdfplumber

    with pdfplumber.open(pdf) as doc:
        p = doc.pages[0]
        words = p.extract_words(keep_blank_chars=False, use_text_flow=False, extra_attrs=[])
        if len(words) < 10:
            return None
        return Page([Word(w["text"], w["x0"], w["top"], w["x1"], w["bottom"], 100.0) for w in words],
                    float(p.width), float(p.height), "text_layer")


def estimate_skew(gray: np.ndarray) -> float:
    """Skew angle in degrees from the long straight lines (table borders, box edges) via a Hough transform;
    falls back to text-line projection when the page has no ruling."""
    import cv2

    small = cv2.resize(gray, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    bw = cv2.adaptiveThreshold(small, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 15)
    lines = cv2.HoughLinesP(bw, 1, np.pi / 1800, threshold=150, minLineLength=small.shape[1] // 4, maxLineGap=8)
    angles = []
    if lines is not None:
        for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4):
            a = np.degrees(np.arctan2(y2 - y1, x2 - x1))
            if abs(a) < 8:
                angles.append(a)
    if len(angles) >= 3:
        return float(np.median(angles))
    best, best_score = 0.0, -1.0       # projection profile: the angle with the sharpest row histogram
    h, w = bw.shape
    for a in np.arange(-5, 5.01, 0.25):
        M = cv2.getRotationMatrix2D((w / 2, h / 2), a, 1)
        r = cv2.warpAffine(bw, M, (w, h), flags=cv2.INTER_NEAREST)
        score = float(np.var(r.sum(axis=1)))
        if score > best_score:
            best, best_score = a, score
    return -best


def remove_rules(g: np.ndarray) -> np.ndarray:
    """Erase table and box borders. Tesseract reads boxed form fields badly when the box lines touch the text."""
    import cv2

    h, w = g.shape
    bw = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    horiz = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(w // 25, 20), 1)))
    vert = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(h // 60, 15))))
    mask = cv2.dilate(cv2.bitwise_or(horiz, vert), np.ones((3, 3), np.uint8))
    out = g.copy()
    out[mask > 0] = 255
    return out


def _rasterise(path: Path, dpi: int) -> Image.Image:
    if path.suffix.lower() != ".pdf":
        return Image.open(path).convert("L")
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", str(dpi), "-gray", "-png", "-singlefile", "-f", "1", "-l", "1", str(path),
                        f"{td}/p"], check=True, capture_output=True)
        return Image.open(f"{td}/p.png").convert("L").copy()


def ocr_image(im: Image.Image, page_w: float | None = None, page_h: float | None = None, lang: str = "eng+deu",
              psm: int = 11, preprocess: bool = True) -> Page:
    """preprocess=True (forms): deskew, contrast stretch, median filter, erase table/box rules. For faint thermal
    print without rulings (receipts) it does more harm than good: switch it off."""
    import cv2
    import pytesseract

    g = np.asarray(im.convert("L"))
    skew = estimate_skew(g) if preprocess else 0.0
    if abs(skew) > 0.15:
        h, w = g.shape
        M = cv2.getRotationMatrix2D((w / 2, h / 2), skew, 1)
        g = cv2.warpAffine(g, M, (w, h), flags=cv2.INTER_CUBIC, borderValue=255)
    # contrast stretch + light denoise; Tesseract binarises internally (Otsu), so no hard threshold here
    if preprocess:
        lo, hi = np.percentile(g, [1, 99])
        g = np.clip((g.astype(np.float32) - lo) * 255.0 / max(hi - lo, 1), 0, 255).astype(np.uint8)
        g = cv2.medianBlur(g, 3)
        g = remove_rules(g)
    cfg = f"--tessdata-dir {TESSDATA} --psm {psm} -c preserve_interword_spaces=1"
    d = pytesseract.image_to_data(Image.fromarray(g), lang=lang, config=cfg, output_type=pytesseract.Output.DICT)
    h, w = g.shape
    sx = (page_w or w) / w
    sy = (page_h or h) / h
    words = []
    for t, x, y, ww, hh, c in zip(d["text"], d["left"], d["top"], d["width"], d["height"], d["conf"]):
        t = t.strip()
        if not t or float(c) < 0:
            continue
        words.append(Word(t, x * sx, y * sy, (x + ww) * sx, (y + hh) * sy, float(c)))
    return Page(words, page_w or w, page_h or h, "ocr", skew, Image.fromarray(g))


def read(path: str | Path, dpi: int = 300, force_ocr: bool = False) -> Page:
    path = Path(path)
    if path.suffix.lower() == ".pdf" and not force_ocr:
        p = _text_layer(path)
        if p is not None:
            return p
    im = _rasterise(path, dpi)
    # report everything in PDF points (A4 = 595 x 842) so layouts compare across sources
    pw, ph = (595.0, 842.0) if path.suffix.lower() == ".pdf" else (None, None)
    return ocr_image(im, pw, ph)
