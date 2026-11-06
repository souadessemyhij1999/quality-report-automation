"""Short summaries of an inspection record, and a grounding check for summaries written by a language model.

Two ways to get a summary:

* `template_summary(...)`: deterministic, built from the validated record. Always available, used in tests and as
  the fallback.
* `llm_summary(...)`: the Copilot-style one. In the Microsoft build this is AI Builder's "Run a prompt" action
  (GPT model in Azure) with the prompt in power-platform/copilot/inspection-summary.prompt.md; here it's an
  Azure OpenAI call that only runs when AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_KEY are set.

Whatever writes the summary, `grounding_check` compares it with the record before anyone sees it: every number,
part number, supplier number, report number and characteristic name in the text must be in the record, the lot
decision must match, and a NOK lot must not be described as fine. If the check fails, the template summary is used
and the failure is logged. A fluent summary with one wrong number is worse than no summary in a quality process.
"""
from __future__ import annotations

import json
import os
import re

from .policy import ROOT, load

PROMPT = ROOT / "power-platform" / "copilot" / "inspection-summary.prompt.md"
DECISION_WORDS = {"accept": "accepted", "reject": "rejected", "conditional": "conditionally released"}


def _fmt(x):
    if x is None:
        return "?"
    return f"{x:g}"


def template_summary(canon: dict, chars: list[dict], exceptions: list[dict]) -> str:
    sup = canon.get("supplier_name") or canon.get("supplier_no") or "unknown supplier"
    part = f"{canon.get('part_no', '?')} ({canon.get('part_name') or 'part'})"
    lot = canon.get("lot_no") or "?"
    dec = DECISION_WORDS.get(canon.get("decision"), "without a readable decision")
    n, nok = len(chars), [c for c in chars if "nok" in (c.get("stated"), c.get("computed"))]
    s = [f"Lot {lot} of {part} from {sup}: {canon.get('sample_size', '?')} of {canon.get('lot_size', '?')} parts "
         f"inspected, {n - len(nok)} of {n} characteristics OK, lot {dec}."]
    for c in nok[:3]:
        if c["type"] == "variable" and c.get("max") is not None:
            worst = c["max"] if abs(c["max"] - c["nominal"]) >= abs(c["min"] - c["nominal"]) else c["min"]
            s.append(f"{c['characteristic']} out of tolerance: {_fmt(worst)} {c['unit']} against "
                     f"{_fmt(c['nominal'])} +{_fmt(c['upper_tol'])}/-{_fmt(c['lower_tol'])}"
                     f"{' (critical)' if c['critical'] else ''}.")
        else:
            s.append(f"{c['characteristic']}: NOK.")
    if canon.get("deviation_no"):
        s.append(f"Deviation {canon['deviation_no']}.")
    qual = [e for e in exceptions if e["severity"] == "quality" and e["code"] != "NOK_LOT"]
    if qual:
        s.append("Check: " + "; ".join(sorted({e["message"].rstrip(".") for e in qual})) + ".")
    return " ".join(s)


def llm_summary(canon: dict, chars: list[dict], exceptions: list[dict], remarks: str = "") -> str | None:
    """Azure OpenAI chat completion with the repo's prompt. Returns None when not configured."""
    ep, key = os.environ.get("AZURE_OPENAI_ENDPOINT"), os.environ.get("AZURE_OPENAI_KEY")
    if not ep or not key:
        return None
    import httpx

    deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini")
    system = PROMPT.read_text(encoding="utf-8")
    record = {"record": canon, "characteristics": chars, "exceptions": exceptions, "supplier_remarks": remarks}
    r = httpx.post(f"{ep}/openai/deployments/{deployment}/chat/completions?api-version=2024-06-01",
                   headers={"api-key": key},
                   json={"messages": [{"role": "system", "content": system},
                                      {"role": "user", "content": json.dumps(record, ensure_ascii=False, default=str)}],
                         "temperature": 0, "max_tokens": 220}, timeout=30)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


# ---------------------------------------------------------------------------------------------- grounding ------
NUM_RE = re.compile(r"(?<![A-Za-z0-9\-])[+\-]?\d+(?:[.,]\d+)?(?![A-Za-z0-9])")
ID_RE = re.compile(r"\b(?:\d{3}-\d{4}-\d{4}|[0-9][A-Z]\d{5}-\d{2}|L\d{6}|DEV-\d{4}-\d{3}|45\d{8}|\d{6})\b")
OK_CLAIMS = re.compile(r"\b(all characteristics (?:are )?(?:ok|within tolerance)|no (?:defects|deviations|issues)|"
                       r"fully conform\w*|passed (?:all|completely))\b", re.I)


def _allowed_numbers(canon, chars) -> set[float]:
    vals = set()

    def add(x):
        if isinstance(x, (int, float)) and x is not None:
            vals.add(round(float(x), 4))

    for v in canon.values():
        if isinstance(v, (int, float)):
            add(v)
        elif isinstance(v, str):
            for m in NUM_RE.findall(v):
                add(float(m.replace(",", ".")))
    for c in chars:
        for k in ("nominal", "upper_tol", "lower_tol", "min", "max", "char_no"):
            add(c.get(k))
        for m in NUM_RE.findall(c.get("characteristic", "")):     # "Spring force at 25 mm"
            add(float(m))
    n = len(chars)
    nok = sum(1 for c in chars if "nok" in (c.get("stated"), c.get("computed")))
    for x in (n, nok, n - nok, 0, 1, 100):
        add(x)
    return vals


def grounding_check(summary: str, canon: dict, chars: list[dict]) -> list[str]:
    """Problems found in `summary`; an empty list means every checkable claim is backed by the record."""
    problems = []
    text = summary
    allowed_ids = {str(v) for v in canon.values() if v is not None}
    for m in ID_RE.findall(text):
        if m not in allowed_ids:
            problems.append(f"identifier {m} is not in the record")
        text = text.replace(m, " ")
    allowed = _allowed_numbers(canon, chars)
    for m in NUM_RE.findall(text):
        x = round(float(m.replace(",", ".")), 4)
        if x not in allowed and abs(x) not in allowed:
            problems.append(f"number {m} is not in the record")
    names = {c["characteristic"].lower() for c in chars}
    nok_names = {c["characteristic"].lower() for c in chars if "nok" in (c.get("stated"), c.get("computed"))}
    low = summary.lower()
    rest = low
    for name in sorted(names, key=len, reverse=True):      # blank out this report's own names first, so that
        rest = rest.replace(name, " ")                     # "thickness" inside "sheet thickness" isn't flagged
    plan_vocab = {c["characteristic"].lower() for p in _plans() for c in p}
    for name in sorted(plan_vocab - names, key=len, reverse=True):
        if re.search(rf"\b{re.escape(name)}\b", rest):
            problems.append(f"characteristic '{name}' is not part of this report")
            rest = rest.replace(name, " ")
    for name in names - nok_names:
        if re.search(rf"\b{re.escape(name)}\b[^.]{{0,40}}\b(out of tolerance|nok|fail)", low):
            problems.append(f"'{name}' is described as failing but is OK")
    dec = canon.get("decision")
    for k, w in DECISION_WORDS.items():
        if k != dec and re.search(rf"\blot (?:was |is )?{w}\b", low):
            problems.append(f"decision '{w}' contradicts the record ({dec})")
    if nok_names and OK_CLAIMS.search(summary):
        problems.append("claims the lot is fully OK although characteristics are NOK")
    if canon.get("supplier_name") is None and re.search(r"\bfrom [A-Z][a-z]+ [A-Z]", summary):
        problems.append("names a supplier that the record doesn't have")
    return problems


def _plans():
    from .validate import master
    return master().plans.values()


def summarize(canon, chars, exceptions, remarks="") -> dict:
    """The summary to show, which writer produced it, and any grounding problems with the LLM version."""
    tpl = template_summary(canon, chars, exceptions)
    try:
        gen = llm_summary(canon, chars, exceptions, remarks)
    except Exception as e:  # noqa: BLE001  (network, quota, content filter: fall back, never block the document)
        return {"text": tpl, "source": "template", "llm_error": str(e)[:200], "problems": []}
    if gen is None:
        return {"text": tpl, "source": "template", "problems": []}
    problems = grounding_check(gen, canon, chars)
    if problems or len(gen.split()) > load()["summary"]["max_words"] * 1.5:
        return {"text": tpl, "source": "template", "rejected_llm_text": gen, "problems": problems}
    return {"text": gen, "source": "llm", "problems": []}
