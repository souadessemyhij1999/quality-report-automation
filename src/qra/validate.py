"""Check an extracted record against the master data and the quality rules, and decide where it goes.

The point of this step is not to be clever about the document, it's to make sure nothing wrong gets booked without
a person seeing it. Every check produces an exception with a code from the policy; the most severe one decides the
queue: blocking (ask the supplier), quality (a quality engineer decides about the lot), data (a data steward checks
the extraction), or none (booked automatically).

The OK/NOK verdict per characteristic is recomputed from the measured values and the tolerances in *our* inspection
plan, not the ones printed on the supplier's report. That catches both supplier mistakes (a value out of tolerance
marked OK) and OCR mistakes in the numbers (they make the recomputed verdict disagree with the printed one).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache

from .extract import Record, norm
from .policy import ROOT, load

MASTER = ROOT / "data" / "master"
PO_PATTERN = re.compile(r"^45\d{8}$")          # our purchase order number range
SEVERITY_ORDER = ["blocking", "data", "quality"]   # data first: a misread value can change the quality verdict


@dataclass
class Master:
    suppliers: dict[str, dict]
    parts: dict[str, dict]
    plans: dict[str, list[dict]]
    sources: set[tuple[str, str]]


@lru_cache(maxsize=2)
def master(path: str = str(MASTER)) -> Master:
    def rows(name):
        with open(f"{path}/{name}.csv", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    plans: dict[str, list[dict]] = {}
    for c in rows("characteristics"):
        for k in ("nominal", "upper_tol", "lower_tol"):
            c[k] = float(c[k]) if c[k] not in ("", None) else None
        c["char_no"] = int(c["char_no"])
        c["critical"] = c["critical"] == "True"
        plans.setdefault(c["part_no"], []).append(c)
    return Master({s["supplier_no"]: s for s in rows("suppliers")}, {p["part_no"]: p for p in rows("parts")}, plans,
                  {(s["supplier_no"], s["part_no"]) for s in rows("approved_sources")})


def iso_required(lot: int, pol=None) -> tuple[str, int]:
    for ub, letter, n in (pol or load())["validation"]["iso2859_level_II"]:
        if lot <= ub:
            return letter, n
    return "Q", 1250


def _ratio(a, b):
    return SequenceMatcher(None, norm(a or ""), norm(b or "")).ratio()


def _edit1(a: str, b: str) -> bool:
    if abs(len(a) - len(b)) > 1:
        return False
    return SequenceMatcher(None, a, b).ratio() >= 1 - 2.5 / max(len(a), len(b), 1)


@dataclass
class Exception_:
    code: str
    severity: str
    message: str
    field: str = ""
    detail: str = ""

    def to_json(self):
        return {"code": self.code, "severity": self.severity, "message": self.message, "field": self.field,
                "detail": self.detail}


@dataclass
class Result:
    exceptions: list[Exception_]
    queue: str
    next_step: str
    canonical: dict                     # the record after master-data look-up: what gets booked
    characteristics: list[dict] = field(default_factory=list)

    @property
    def codes(self):
        return sorted({e.code for e in self.exceptions})

    def to_json(self):
        return {"queue": self.queue, "next_step": self.next_step, "exceptions": [e.to_json() for e in self.exceptions],
                "canonical": self.canonical, "characteristics": self.characteristics}


def validate(rec: Record, received: date, seen_report_nos: set[str] | None = None, pol: dict | None = None,
             m: Master | None = None) -> Result:
    pol = pol or load()
    m = m or master()
    v = pol["validation"]
    ex: list[Exception_] = []

    def add(code, fieldname="", detail=""):
        e = pol["exceptions"][code]
        ex.append(Exception_(code, e["severity"], e["text"], fieldname, detail))

    if rec.page_conf < v["min_page_confidence"]:
        add("UNREADABLE", detail=f"mean OCR confidence {rec.page_conf:.0f}")
        return _route(ex, pol, {}, [])
    found = sum(1 for k in v["required_fields"] if rec.get(k) is not None)
    if not rec.rows and found < len(v["required_fields"]) // 2:
        add("UNKNOWN_FORMAT", detail=f"{found} of {len(v['required_fields'])} required fields and no table found")
        return _route(ex, pol, {k: rec.get(k) for k in rec.fields if rec.get(k) is not None and not isinstance(rec.get(k), date)}, [])

    canon = {k: rec.get(k) for k in rec.fields}
    # ---- required fields, formats, confidence
    for k in v["required_fields"]:
        if rec.get(k) is None:
            raw = rec.fields[k].raw if k in rec.fields else ""
            add("UNPARSEABLE" if raw else "MISSING_FIELD", k, raw)
    po = rec.get("po_no")
    if po is not None and not PO_PATTERN.match(str(po)):
        add("UNPARSEABLE", "po_no", f"'{rec.fields['po_no'].raw}' is not a 10-digit PO number starting with 45")
    for k, val in rec.fields.items():
        if val.value not in (None, "") and val.conf < v["min_field_confidence"] and k not in ("remarks", "part_name",
                                                                                              "supplier_name"):
            add("LOW_CONFIDENCE", k, f"'{val.raw}' read with confidence {val.conf:.0f}")
    # ---- master data
    sup = m.suppliers.get(str(rec.get("supplier_no") or ""))
    if sup is None:
        guess = max(m.suppliers.values(), key=lambda s: _ratio(s["supplier_name"], rec.get("supplier_name")))
        add("UNKNOWN_SUPPLIER", "supplier_no", f"closest by name: {guess['supplier_no']} {guess['supplier_name']}")
    else:
        canon["supplier_name"] = sup["supplier_name"]
        if rec.get("supplier_name") and _ratio(sup["supplier_name"], rec.get("supplier_name")) < 0.8:
            add("SUPPLIER_MISMATCH", "supplier_name", f"master: {sup['supplier_name']}")
    pno = str(rec.get("part_no") or "")
    part = m.parts.get(pno)
    if part is None and pno:
        cands = [p for p in m.parts if _edit1(p, pno)]
        add("UNKNOWN_PART", "part_no", f"did you mean {cands[0]}?" if len(cands) == 1 else "")
    elif part is not None:
        canon["part_name"] = part["part_name"]
        if sup is not None and (sup["supplier_no"], pno) not in m.sources:
            add("PART_NOT_FROM_SUPPLIER", "part_no", f"{pno} is not an approved source part for {sup['supplier_no']}")
        rev = rec.get("drawing_rev")
        if rev and str(rev).upper() != part["current_rev"]:
            add("OUTDATED_REVISION", "drawing_rev", f"report: {rev}, current: {part['current_rev']}")
    # ---- dates and duplicates
    d = rec.get("inspection_date")
    if isinstance(d, date):
        if (d - received).days > v["future_date_tolerance_days"] or (received - d).days > v["max_inspection_age_days"]:
            add("DATE_IMPLAUSIBLE", "inspection_date", f"{d} vs received {received}")
    if seen_report_nos is not None and rec.get("report_no") in seen_report_nos:
        add("DUPLICATE_REPORT", "report_no", str(rec.get("report_no")))
    # ---- sampling (ISO 2859-1 level II)
    lot, n = rec.get("lot_size"), rec.get("sample_size")
    if isinstance(lot, int) and isinstance(n, int):
        letter, need = iso_required(lot, pol)
        canon["iso_code_letter"], canon["iso_sample_required"] = letter, need
        if n < need:
            add("SAMPLE_TOO_SMALL", "sample_size", f"lot {lot} -> code {letter}, sample {need} required, {n} inspected")
    # ---- characteristics against our inspection plan
    chars = []
    plan = m.plans.get(pno, [])
    any_nok = False
    if plan:
        matched = _match_rows(rec.rows, plan)
        if len([1 for p, r in matched if r is not None]) < len(plan):
            missing = [p["characteristic"] for p, r in matched if r is None]
            add("CHARACTERISTICS_MISSING", "rows", ", ".join(missing))
        for p, r in matched:
            c = {"char_no": p["char_no"], "characteristic": p["characteristic"], "critical": p["critical"],
                 "type": p["type"], "nominal": p["nominal"], "upper_tol": p["upper_tol"], "lower_tol": p["lower_tol"],
                 "unit": p["unit"], "min": None, "max": None, "stated": None, "computed": None}
            if r is not None:
                c["min"], c["max"], c["stated"] = r.get("min"), r.get("max"), r.get("result")
                if p["type"] == "variable":
                    if c["min"] is None or c["max"] is None:
                        add("UNPARSEABLE", f"row {p['char_no']}", "measured value not readable")
                    else:
                        lo, hi = p["nominal"] - p["lower_tol"], p["nominal"] + p["upper_tol"]
                        c["computed"] = "ok" if lo - 1e-9 <= c["min"] and c["max"] <= hi + 1e-9 else "nok"
                        if r.get("nominal") is not None and abs(r["nominal"] - p["nominal"]) > 1e-6:
                            add("LOW_CONFIDENCE", f"row {p['char_no']}",
                                f"nominal on report {r['nominal']} differs from plan {p['nominal']}")
                else:
                    c["computed"] = c["stated"]
                if c["stated"] is None and p["type"] == "variable" and c["computed"] == "ok":
                    # printed OK/NOK unreadable (German "i.O." is a known OCR weak spot), but every measured value
                    # is readable and inside our tolerance: the verdict comes from the values, as it would anyway
                    c["stated_unread"] = True
                elif c["stated"] is None:
                    add("UNPARSEABLE", f"row {p['char_no']}", "OK/NOK not readable")
                elif c["computed"] is not None and c["computed"] != c["stated"]:
                    add("RESULT_CONTRADICTS_VALUES", f"row {p['char_no']}",
                        f"{p['characteristic']}: report says {c['stated'].upper()}, values give {c['computed'].upper()}"
                        f" ({c['min']}..{c['max']} vs {p['nominal']} +{p['upper_tol']}/-{p['lower_tol']})")
            any_nok |= "nok" in (c["stated"], c["computed"])
            chars.append(c)
    elif rec.rows:
        any_nok = any(r.get("result") == "nok" for r in rec.rows)
    # ---- lot decision
    dec = rec.get("decision")
    if any_nok and dec == "accept" and not rec.get("deviation_no"):
        add("DECISION_INCONSISTENT", "decision", "accepted with NOK characteristic(s) and no deviation number")
    if any_nok or dec in ("reject", "conditional"):
        add("NOK_LOT", "decision", f"decision on report: {dec}")
    canon["n_characteristics"] = len(chars) or len(rec.rows)
    canon["n_nok"] = sum(1 for c in chars if "nok" in (c["stated"], c["computed"]))
    for k, val in list(canon.items()):
        if isinstance(val, date):
            canon[k] = val.isoformat()
    return _route(ex, pol, canon, chars)


def _match_rows(rows: list[dict], plan: list[dict]) -> list[tuple[dict, dict | None]]:
    """Pair report rows with plan characteristics by name (fuzzy), falling back to position."""
    out, used = [], set()
    for i, p in enumerate(plan):
        best, best_s = None, 0.0
        for j, r in enumerate(rows):
            if j in used:
                continue
            s = _ratio(p["characteristic"], r.get("characteristic"))
            if s > best_s:
                best, best_s = j, s
        if best is not None and best_s >= 0.7:
            used.add(best)
            out.append((p, rows[best]))
        elif i < len(rows) and i not in used and best_s >= 0.4:
            used.add(i)
            out.append((p, rows[i]))
        else:
            out.append((p, None))
    return out


def _route(ex, pol, canon, chars) -> Result:
    sev = {e.severity for e in ex}
    level = next((s for s in SEVERITY_ORDER if s in sev), "none")
    rule = next(r for r in pol["routing"] if r["when"] == level)
    return Result(ex, rule["queue"], rule["step"], canon, chars)
