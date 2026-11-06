"""Turn positioned words into an inspection record: header fields plus the characteristics table.

No template per supplier. The extractor groups words into lines, finds the field labels from the policy (English
and German, matched fuzzily so OCR slips like "NennmaB" or "Prufbericht" still match), takes the words to the right
of a label as its value, and reads the table by finding its header row and assigning words to columns by position.
Every value keeps the lowest OCR confidence of the words it was built from, so validation can send uncertain values
to a person instead of booking them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher

import numpy as np

from .ocr import Page, Word
from .policy import load

UMLAUT = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss", "é": "e", "è": "e"})


def norm(t: str) -> str:
    t = t.lower().translate(UMLAUT)
    return re.sub(r"[^a-z0-9#+\-/]", "", t)


def similar(a: str, b: str, threshold: float = 0.84) -> bool:
    if a == b:
        return True
    if min(len(a), len(b)) < 4:
        return False
    return SequenceMatcher(None, a, b).ratio() >= threshold


@dataclass
class Value:
    value: object
    raw: str
    conf: float
    words: list[Word] = field(default_factory=list, repr=False)

    def box(self):
        if not self.words:
            return None
        return (min(w.x0 for w in self.words), min(w.y0 for w in self.words), max(w.x1 for w in self.words),
                max(w.y1 for w in self.words))


@dataclass
class Record:
    fields: dict[str, Value]
    rows: list[dict]
    page_conf: float
    source: str
    table_found: bool

    def get(self, k, default=None):
        v = self.fields.get(k)
        return default if v is None or v.value in (None, "") else v.value

    def to_json(self) -> dict:
        return {"fields": {k: {"value": (v.value.isoformat() if isinstance(v.value, date) else v.value), "raw": v.raw,
                               "conf": round(v.conf, 1)} for k, v in self.fields.items()},
                "rows": [{k: (round(x, 1) if k == "conf" else x) for k, x in r.items() if k != "words"} for r in self.rows],
                "page_conf": round(self.page_conf, 1), "source": self.source, "table_found": self.table_found}


# --------------------------------------------------------------------------------------------- lines -----------
def lines(words: list[Word]) -> list[list[Word]]:
    if not words:
        return []
    hs = np.median([w.y1 - w.y0 for w in words])
    out: list[list[Word]] = []
    for w in sorted(words, key=lambda w: w.cy):
        if out and abs(np.mean([x.cy for x in out[-1]]) - w.cy) < 0.55 * hs:
            out[-1].append(w)
        else:
            out.append([w])
    return [sorted(line, key=lambda w: w.x0) for line in out]


# --------------------------------------------------------------------------------------------- labels ----------
def _label_index(pol) -> list[tuple[list[str], str]]:
    idx = []
    for fieldname, variants in pol["labels"].items():
        for v in variants:
            idx.append(([norm(t) for t in v.split()], fieldname))
    return sorted(idx, key=lambda x: -sum(len(t) for t in x[0]))      # longest labels first


def find_labels(line: list[Word], idx) -> list[tuple[int, int, str]]:
    """Non-overlapping (start, end, field) label matches in a line, longest first."""
    toks = [norm(w.text) for w in line]
    used = [False] * len(toks)
    hits = []
    for parts, fname in idx:
        n = len(parts)
        for s in range(len(toks) - n + 1):
            if any(used[s:s + n]):
                continue
            if all(similar(toks[s + j], parts[j]) for j in range(n)):
                exact = all(toks[s + j] == parts[j] for j in range(n))
                if not exact and not line[s + n - 1].text.endswith((":", ".")):
                    continue      # fuzzy matches only count when they look like a label ("Prufbericht Nr.:")
                # a label is followed by ':' or is the first thing in a box; avoid matching values ("Lot" in a
                # remark) by requiring the label's last word to end with ':' or '.' or the next word to be far
                last = line[s + n - 1].text
                nxt = line[s + n] if s + n < len(line) else None
                if not (last.endswith((":", ".")) or nxt is None or nxt.x0 - line[s + n - 1].x1 > 12):
                    continue
                hits.append((s, s + n, fname))
                for j in range(s, s + n):
                    used[j] = True
    return sorted(hits)


# --------------------------------------------------------------------------------------------- parsing ---------
NUM = re.compile(r"^[+\-±]?\d+(?:[.,]\d+)?$")


def num(t: str):
    t = t.strip().replace(" ", "").replace("O", "0").replace("o", "0") if t else t
    if not t:
        return None
    t = t.lstrip("±")
    if re.fullmatch(r"[+\-]?\d+,\d+", t):
        t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def parse_date(t: str):
    t = t.strip().replace(" ", "")
    for rx, order in [(r"(\d{4})-(\d{1,2})-(\d{1,2})", "ymd"), (r"(\d{1,2})[./](\d{1,2})[./](\d{4})", "dmy")]:
        m = re.search(rx, t)
        if m:
            a, b, c = map(int, m.groups())
            y, mo, d = (a, b, c) if order == "ymd" else (c, b, a)
            try:
                return date(y, mo, d)
            except ValueError:
                return None
    return None


def parse_int(t: str):
    t = t.replace(".", "").replace(",", "").replace(" ", "").replace("O", "0").replace("o", "0")
    t = t.replace("l", "1").replace("I", "1")
    return int(t) if t.isdigit() else None


def map_choice(t: str, choices: dict[str, list[str]]):
    n = norm(t)
    best = None
    for key in sorted(choices, key=lambda k: k != "conditional"):        # 'conditional release' before 'release'
        for v in sorted(choices[key], key=len, reverse=True):
            nv = norm(v)
            if nv and (nv in n or similar(n, nv)):
                if best is None or len(nv) > best[1]:
                    best = (key, len(nv))
    return best[0] if best else None


def result_of(t: str, pol):
    n = norm(t)
    if not n:
        return None
    n = n.replace("0", "o").replace("1", "i").replace("l", "i")      # OCR reads i.O. as 1.0. or l.O.
    for v in pol["result_values"]["nok"]:
        if norm(v).replace("l", "i") == n or (len(norm(v)) > 2 and similar(n, norm(v))):
            return "nok"
    for v in pol["result_values"]["ok"]:
        if norm(v) == n or (len(norm(v)) > 2 and similar(n, norm(v))):
            return "ok"
    return None


FIELD_PARSERS = {"lot_size": parse_int, "sample_size": parse_int, "inspection_date": parse_date}


def clean_value(fname: str, ws: list[Word], pol):
    raw = " ".join(w.text for w in ws).strip(" :")
    if fname in FIELD_PARSERS:
        return FIELD_PARSERS[fname](raw), raw
    if fname == "decision":
        return map_choice(raw, pol["decision_values"]), raw
    if fname in ("supplier_no", "po_no"):
        d = re.sub(r"\D", "", raw.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1"))
        return (d or None), raw
    if fname in ("report_no", "part_no", "lot_no"):
        return (re.sub(r"[.,;:|]+$", "", re.sub(r"\s+", "", raw)) or None), raw
    if fname in ("deviation_no",):
        return (raw or None), raw
    if fname == "drawing_rev":                       # one or two characters; OCR doubles letters ("Cc")
        t = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
        if len(t) > 1 and len(set(t)) == 1:
            t = t[0]
        return (t or None), raw
    if fname == "remarks" and norm(raw) in ("none", "keine", "nil", "na", "-"):
        return None, raw
    return (raw or None), raw


# --------------------------------------------------------------------------------------------- table -----------
def _col_index(pol):
    idx = []
    for col, variants in pol["table_columns"].items():
        for v in variants:
            idx.append(([norm(t) for t in v.split()], col))
    return sorted(idx, key=lambda x: -len(x[0]))


def find_header(lns, pol):
    cidx = _col_index(pol)
    for li, line in enumerate(lns):
        toks = [norm(w.text) for w in line]
        used = [False] * len(toks)
        cols = []
        for parts, col in cidx:
            n = len(parts)
            for s in range(len(toks) - n + 1):
                if any(used[s:s + n]):
                    continue
                if all(similar(toks[s + j], parts[j], 0.78) for j in range(n)):
                    cols.append((line[s].x0, col))
                    for j in range(s, s + n):
                        used[j] = True
        if len({c for _, c in cols}) >= 3 and any(c == "characteristic" for _, c in cols):
            return li, sorted(cols)
    return None, []


def parse_table(lns, pol):
    hi, cols = find_header(lns, pol)
    if hi is None:
        return [], None
    starts = [x for x, _ in cols]
    names = [c for _, c in cols]
    rows = []
    row_h = float(np.median([w.y1 - w.y0 for w in lns[hi]]))
    prev_y = lns[hi][0].cy
    for line in lns[hi + 1:]:
        lbl = find_labels(line, _label_index(pol))
        if lbl and lbl[0][2] in ("decision", "remarks", "deviation_no"):
            break
        if len(line) < 2 or line[0].cy - prev_y > 3.2 * row_h:
            break             # the table ends at the first big vertical gap
        cells: dict[str, list[Word]] = {n: [] for n in names}
        for w in line:
            k = max([i for i, s in enumerate(starts) if s <= w.x0 + 6] or [0])
            cells[names[k]].append(w)
        r = {"conf": min(w.conf for w in line), "words": line}
        txt = {k: " ".join(w.text for w in v) for k, v in cells.items()}
        r["char_no"] = parse_int(txt.get("char_no", "")) if "char_no" in txt else None
        r["characteristic"] = txt.get("characteristic", "").strip()
        r["nominal"] = num(txt.get("nominal", "").split(" ")[0]) if txt.get("nominal") else None
        r["upper_tol"] = num(txt.get("upper_tol", "")) if txt.get("upper_tol") else None
        r["lower_tol"] = num(txt.get("lower_tol", "")) if txt.get("lower_tol") else None
        if txt.get("tolerance"):
            m = re.search(r"\+?\s*([\d.,]+)\s*/\s*-\s*([\d.,]+)", txt["tolerance"])
            if m:
                r["upper_tol"], r["lower_tol"] = num(m.group(1)), num(m.group(2))
        if r["lower_tol"] is not None:
            r["lower_tol"] = abs(r["lower_tol"])
        r["min"] = num(txt.get("measured_min", "")) if txt.get("measured_min") else None
        r["max"] = num(txt.get("measured_max", "")) if txt.get("measured_max") else None
        if txt.get("measured"):
            v = num(txt["measured"])
            r["min"] = r["max"] = v
        r["result"] = result_of(txt.get("result", ""), pol)
        if r["result"] is None:                   # header word misread: the result is the last word of the row
            r["result"] = result_of(line[-1].text, pol)
        if r["nominal"] is None and "nominal" not in names or (r["nominal"] is None and txt.get("characteristic")):
            parts = r["characteristic"].rsplit(" ", 1) if r["characteristic"] else []
            if len(parts) == 2 and num(parts[1]) is not None:     # nominal glued to the characteristic column
                r["characteristic"], r["nominal"] = parts[0], num(parts[1])
            elif len(parts) == 2 and norm(parts[1]) in ("visual", "visuell"):
                r["characteristic"] = parts[0]
        r["type"] = "variable" if r["nominal"] is not None else "attribute"
        if r["char_no"] is None:          # OCR often drops lone digits next to a table border
            r["char_no"] = len(rows) + 1
        if not r["characteristic"]:
            break
        rows.append(r)
        prev_y = line[0].cy
    return rows, hi


# --------------------------------------------------------------------------------------------- main ------------
def extract(page: Page, pol: dict | None = None) -> Record:
    pol = pol or load()
    lns = lines(page.words)
    rows, header_line = parse_table(lns, pol)
    idx = _label_index(pol)
    fields: dict[str, Value] = {}
    for li, line in enumerate(lns):
        in_table = header_line is not None and header_line <= li < header_line + 1 + len(rows)
        if in_table:
            continue
        hits = find_labels(line, idx)
        for k, (_s, e, fname) in enumerate(hits):
            if fname in fields:
                continue
            end = hits[k + 1][0] if k + 1 < len(hits) else len(line)
            ws = line[e:end]
            # stop at a big horizontal gap (next box), except for free text
            if fname not in ("remarks",):
                cut = len(ws)
                for j in range(1, len(ws)):
                    if ws[j].x0 - ws[j - 1].x1 > 45:
                        cut = j
                        break
                ws = ws[:cut]
            if fname == "remarks":     # remarks run over the following lines until the footer
                for nxt in lns[li + 1:li + 6]:
                    if any(norm(w.text).startswith(("signature", "unterschrift")) for w in nxt):
                        break
                    if nxt and nxt[0].x0 > line[0].x0 + 30:
                        ws = ws + nxt
            ws = [w for w in ws if norm(w.text)]
            val, raw = clean_value(fname, ws, pol)
            conf = min((w.conf for w in ws), default=0.0)
            fields[fname] = Value(val, raw, conf, ws)
    return Record(fields, rows, page.mean_conf, page.source, header_line is not None)
