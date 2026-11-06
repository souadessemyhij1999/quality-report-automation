"""HTTP API the Power Automate flows call.

    uvicorn qra.api:app --port 8000          (docs at /docs)

* POST /process            a PDF/image -> extracted record, validation (exceptions, queue), summary. Stateless: the
                           flow stores the result in the "Inspection documents" list.
* POST /validate           a (possibly corrected) record -> validation. The review screen calls it after every edit.
* POST /grounding-check    a summary written by AI Builder's prompt + the record -> problems (empty = safe to show)
* GET  /reports/weekly     the management report as HTML (from the local workflow database)

Auth: set QRA_API_KEY; every call then needs the `x-api-key` header. Without it, only localhost may call.
"""
from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import extract, ocr
from .summarize import grounding_check, summarize
from .validate import validate
from .workflow import record_from_json

app = FastAPI(title="Inspection report automation API", version="1.0")
MAX_BYTES = 15 * 1024 * 1024
ALLOWED = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}


def auth(request: Request, x_api_key: str | None = Header(default=None)):
    key = os.environ.get("QRA_API_KEY")
    if key:
        if x_api_key != key:
            raise HTTPException(401, "missing or wrong x-api-key")
    elif request.client and request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(401, "set QRA_API_KEY to accept remote calls")


@app.get("/health")
def health():
    from .policy import load
    return {"ok": True, "policy_version": load()["version"]}


@app.post("/process", dependencies=[Depends(auth)])
async def process(file: UploadFile = File(...), received: date = Form(...), seen_report_nos: str = Form("")):
    suffix = Path(file.filename or "x.pdf").suffix.lower()
    if suffix not in ALLOWED:
        raise HTTPException(415, f"unsupported file type {suffix}")
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "file too large")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / f"doc{suffix}"
        p.write_bytes(data)
        try:
            page = ocr.read(p)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(422, f"could not read the document: {e}") from None
    rec = extract.extract(page)
    seen = {s.strip() for s in seen_report_nos.split(",") if s.strip()}
    res = validate(rec, received, seen)
    summ = summarize(res.canonical, res.characteristics, [e.to_json() for e in res.exceptions],
                     str(rec.get("remarks") or ""))
    return {"record": rec.to_json(), "validation": res.to_json(), "summary": summ}


class ValidateIn(BaseModel):
    record: dict
    received: date
    seen_report_nos: list[str] = []


@app.post("/validate", dependencies=[Depends(auth)])
def validate_endpoint(body: ValidateIn):
    res = validate(record_from_json(body.record), body.received, set(body.seen_report_nos))
    return res.to_json()


class GroundIn(BaseModel):
    summary: str
    canonical: dict
    characteristics: list[dict]


@app.post("/grounding-check", dependencies=[Depends(auth)])
def grounding(body: GroundIn):
    problems = grounding_check(body.summary, body.canonical, body.characteristics)
    return {"ok": not problems, "problems": problems}


@app.get("/reports/weekly", response_class=HTMLResponse, dependencies=[Depends(auth)])
def weekly(week_ending: date):
    from .reports import weekly_html
    from .workflow import DB
    return weekly_html(os.environ.get("QRA_DB", str(DB)), week_ending)


# ---- audit log (the flows write through here so the hash chain is computed in one place) --------------------------
def _wf():
    from .workflow import DB, Workflow
    return Workflow(os.environ.get("QRA_DB", str(DB)))


class AuditIn(BaseModel):
    actor: str
    action: str
    doc_id: str | None = None
    payload: dict = {}


@app.post("/audit", dependencies=[Depends(auth)])
def audit_append(body: AuditIn):
    return {"hash": _wf().audit.append(body.actor, body.action, body.doc_id, body.payload)}


@app.get("/audit/correctors", dependencies=[Depends(auth)])
def audit_correctors(doc_id: str):
    """Everyone who corrected or cleared data on this document (they may not decide on the lot)."""
    return sorted(_wf()._correctors(doc_id))


@app.get("/audit/verify", dependencies=[Depends(auth)])
def audit_verify():
    ok, broken = _wf().audit.verify()
    return {"ok": ok, "first_broken_seq": broken}


class ApplyIn(BaseModel):
    record: dict
    corrections: list[dict]          # [{field, value}] as typed in the review screen
    received: date
    actor: str
    reason: str
    doc_id: str
    seen_report_nos: list[str] = []


@app.post("/review/apply", dependencies=[Depends(auth)])
def review_apply(body: ApplyIn):
    """Apply the fields a reviewer changed, log each change (old, new, who, why), re-validate."""
    if not body.reason.strip():
        raise HTTPException(422, "a correction needs a reason")
    rec = body.record
    log = _wf().audit
    for c in body.corrections:
        f, new = c["field"], str(c.get("value", "")).strip()
        old = rec["fields"].get(f, {})
        if str(old.get("raw", "")).strip() == new:
            continue
        rec["fields"][f] = {"value": new or None, "raw": new, "conf": 100.0, "corrected_by": body.actor}
        log.append(body.actor, "corrected", body.doc_id, {"field": f, "old": old.get("raw"), "new": new,
                                                         "reason": body.reason})
    r = record_from_json(rec)
    for k in ("lot_size", "sample_size"):           # typed back from text boxes
        v = r.fields.get(k)
        if v is not None and isinstance(v.value, str):
            v.value = int(v.value) if v.value.isdigit() else None
    if "inspection_date" in r.fields and isinstance(r.fields["inspection_date"].value, str):
        r.fields["inspection_date"].value = extract.parse_date(r.fields["inspection_date"].value)
    res = validate(r, body.received, set(body.seen_report_nos))
    status = {"auto_approved": "booked"}.get(res.queue, res.queue)
    return {"status": status, "record": r.to_json(), "validation": res.to_json(),
            "open_text": "\n".join(f"{e.code}: {e.message} {e.detail}".strip() for e in res.exceptions)}
