"""Compare an extracted record with the ground truth of a generated report."""
from __future__ import annotations

import re
from datetime import date

FIELDS = ["report_no", "supplier_name", "supplier_no", "part_no", "part_name", "drawing_rev", "po_no", "lot_no",
          "lot_size", "sample_size", "inspection_date", "inspector", "decision", "deviation_no"]


def _canon(v):
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return re.sub(r"\s+", " ", str(v)).strip()


def field_hits(rec_json: dict, gt: dict) -> dict[str, bool]:
    """Exact match per header field (after whitespace clean-up). A field that is truly empty counts as correct when
    nothing was extracted."""
    out = {}
    for k in FIELDS:
        got = _canon((rec_json["fields"].get(k) or {}).get("value"))
        out[k] = got == _canon(gt["fields"].get(k))
    return out


def _close(a, b, nd):
    return a is not None and b is not None and abs(a - b) < 0.5 * 10 ** -nd + 1e-9


def row_hits(rec_json: dict, gt: dict) -> list[dict]:
    """Per ground-truth row: was the row found, and are its numbers and stated result right?"""
    rows = rec_json["rows"]
    out = []
    for i, g in enumerate(gt["rows"]):
        r = rows[i] if i < len(rows) else None
        h = {"found": r is not None}
        if r is None:
            h.update(values=False, result=False, booked_right=False)
        else:
            if g["type"] == "variable":
                worst = g["max"] if abs(g["max"] - g["nominal"]) >= abs(g["min"] - g["nominal"]) else g["min"]
                nums = [_close(r.get("nominal"), g["nominal"], g["nd"]), _close(r.get("upper_tol"), g["upper_tol"], g["nd"]),
                        _close(r.get("lower_tol"), g["lower_tol"], g["nd"])]
                if gt["layout"] in ("A", "B"):
                    nums += [_close(r.get("min"), g["min"], g["nd"]), _close(r.get("max"), g["max"], g["nd"])]
                else:
                    nums += [_close(r.get("max"), worst, g["nd"])]
                h["values"] = all(nums)
            else:
                h["values"] = r.get("nominal") is None
            h["result"] = r.get("result") == ("ok" if g["stated_ok"] else "nok")
        # what gets booked: the values, and the verdict (an unreadable printed OK on a variable row whose values are
        # all in tolerance is booked as OK from the values, which is right when the truth is OK)
        h["booked_right"] = h["values"] and (h["result"] or (r is not None and r.get("result") is None and
                                                             g["type"] == "variable" and g["stated_ok"] and g["true_ok"]))
        out.append(h)
    return out
