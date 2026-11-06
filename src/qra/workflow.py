"""The document workflow: intake, processing, review queues, approvals, booking. SQLite plus the audit log.

States of a document:

    received ─► processed ─┬─► booked                        (no exception: straight-through)
                           ├─► data_review ──(steward corrects/confirms, re-validated)──► ...
                           ├─► quality_decision ──(quality engineer: accept / reject / conditional)──► booked
                           │        └─ conditional ─► qm_approval ──(QM head, a different person)──► booked
                           ├─► supplier_request ──(supplier sends a new version)──► received
                           └─► failed ──(retried up to 3 times)──► dead_letter

In the Microsoft build the same states live in a Dataverse/SharePoint "Inspection documents" list; Power Automate
moves documents between them and Power Apps is the review screen. This module is the reference implementation the
flows are written against, and it runs on its own for the demo and the tests.

Rules that are enforced here, not left to good intentions:
* nothing is booked with an open exception unless a named person cleared it, with a reason
* every correction keeps the original OCR value in the audit log
* the person who corrected a document's data can't also make the quality decision on it, and a conditional
  release needs a second, different person (four-eyes)
* a processing crash never loses a document: it's retried and then parked in the dead-letter queue
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import traceback
from datetime import date, datetime, timezone
from pathlib import Path

from . import extract, ocr
from .audit import AuditLog
from .policy import ROOT, load
from .summarize import summarize
from .validate import validate

DB = ROOT / "data" / "workflow.db"
MAX_ATTEMPTS = 3

SCHEMA = """
create table if not exists documents (
    doc_id text primary key,
    file text not null,
    sha256 text not null unique,
    received text not null,
    status text not null,
    attempts integer not null default 0,
    record text, validation text, summary text,
    decision text, decided_by text, deviation_no text,
    booked_at text, updated_at text not null
);
"""


class WorkflowError(Exception):
    pass


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Workflow:
    def __init__(self, path: str | Path = DB, read=ocr.read, clock=None):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.con.executescript(SCHEMA)
        self.audit = AuditLog(self.con)
        self.read = read           # injectable, so tests and the evaluation can reuse cached OCR
        self.clock = clock or (lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    # ---------------------------------------------------------------------------------------------- helpers ----
    def _now(self):
        return self.clock()

    def _set(self, doc_id, **kw):
        kw["updated_at"] = self._now()
        cols = ", ".join(f"{k} = ?" for k in kw)
        self.con.execute(f"update documents set {cols} where doc_id = ?", (*[
            json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else v for v in kw.values()],
            doc_id))

    def _log(self, actor, action, doc_id=None, payload=None):
        return self.audit.append(actor, action, doc_id, payload, at=self._now())

    def get(self, doc_id) -> dict:
        r = self.con.execute("select * from documents where doc_id = ?", (doc_id,)).fetchone()
        if r is None:
            raise KeyError(doc_id)
        cols = [c[0] for c in self.con.execute("select * from documents limit 0").description]
        d = dict(zip(cols, r))
        for k in ("record", "validation", "summary"):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def queue(self, status: str | None = None) -> list[dict]:
        q = "select doc_id, status, received, updated_at from documents"
        rows = self.con.execute(q + (" where status = ?" if status else "") + " order by received, doc_id",
                                (status,) if status else ()).fetchall()
        return [dict(zip(("doc_id", "status", "received", "updated_at"), r)) for r in rows]

    def _seen_report_nos(self, exclude: str) -> set[str]:
        out = set()
        for doc_id, rec in self.con.execute("select doc_id, record from documents where record is not null and "
                                            "status not in ('failed', 'dead_letter', 'superseded')"):
            if doc_id != exclude:
                v = json.loads(rec)["fields"].get("report_no", {}).get("value")
                if v:
                    out.add(v)
        return out

    # ---------------------------------------------------------------------------------------------- intake -----
    def ingest(self, path: str | Path, received: date, doc_id: str | None = None, actor: str = "mailbox") -> str:
        """Register a new document. The same file twice (same SHA-256) is not processed again."""
        path = Path(path)
        h = sha256(path)
        dup = self.con.execute("select doc_id from documents where sha256 = ?", (h,)).fetchone()
        if dup:
            self._log(actor, "duplicate_file_ignored", dup[0], {"file": path.name})
            return dup[0]
        doc_id = doc_id or f"D{self.con.execute('select count(*) from documents').fetchone()[0] + 1:05d}"
        self.con.execute("insert into documents (doc_id, file, sha256, received, status, updated_at) values "
                         "(?,?,?,?,?,?)", (doc_id, str(path), h, received.isoformat(), "received", self._now()))
        self._log(actor, "received", doc_id, {"file": path.name, "sha256": h})
        return doc_id

    def process(self, doc_id: str, actor: str = "system") -> str:
        d = self.get(doc_id)
        try:
            page = self.read(d["file"])
            rec = extract.extract(page)
        except Exception as e:  # noqa: BLE001  (any failure is parked, never lost)
            attempts = d["attempts"] + 1
            status = "dead_letter" if attempts >= MAX_ATTEMPTS else "failed"
            self._set(doc_id, attempts=attempts, status=status)
            self._log(actor, "processing_failed", doc_id, {"attempt": attempts, "error": repr(e)[:300],
                                                                   "trace": traceback.format_exc()[-600:], "status": status})
            return status
        self._log(actor, "extracted", doc_id, {"source": rec.source, "page_conf": round(rec.page_conf, 1),
                                                       "fields": {k: v.raw for k, v in rec.fields.items()},
                                                       "rows": len(rec.rows)})
        return self._validate_and_route(doc_id, rec.to_json(), actor, rec=rec)

    def _validate_and_route(self, doc_id, rec_json, actor, rec=None) -> str:
        d = self.get(doc_id)
        if rec is None:
            rec = record_from_json(rec_json)
        res = validate(rec, date.fromisoformat(d["received"]), self._seen_report_nos(doc_id))
        cleared = set((d["validation"] or {}).get("cleared", []))
        open_ex = [e for e in res.exceptions if _ex_key(e.to_json()) not in cleared]
        sev = {e.severity for e in open_ex}
        status = ("supplier_request" if "blocking" in sev else "data_review" if "data" in sev
                  else "quality_decision" if "quality" in sev else "booked")
        summ = summarize(res.canonical, res.characteristics, [e.to_json() for e in res.exceptions],
                         str(rec.get("remarks") or ""))
        val = res.to_json() | {"cleared": sorted(cleared), "open": [e.to_json() for e in open_ex]}
        kw = {"record": rec_json, "validation": val, "summary": summ, "status": status}
        if status == "booked":
            # "auto" only when no person touched the document: that's what straight-through means in the reports
            kw.update(booked_at=self._now(), decision=res.canonical.get("decision"),
                      decided_by="auto" if actor == "system" else actor)
        self._set(doc_id, **kw)
        self._log(actor, "validated", doc_id, {"status": status, "exceptions": [e.code for e in res.exceptions],
                                                       "open": [e.code for e in open_ex],
                                                       "summary_source": summ["source"]})
        if status == "booked":
            self._log(actor, "booked", doc_id, {"decision": res.canonical.get("decision"),
                                                "how": "straight-through" if actor == "system" else "after review"})
        return status

    # ---------------------------------------------------------------------------------------------- reviews ----
    def correct(self, doc_id: str, field: str, new_value, actor: str, reason: str):
        """A data steward fixes a field (or a table cell 'row:3:max'). The old value stays in the audit log."""
        d = self.get(doc_id)
        if d["status"] not in ("data_review", "quality_decision"):
            raise WorkflowError(f"{doc_id} is {d['status']}; corrections only during review")
        if not reason.strip():
            raise WorkflowError("a correction needs a reason")
        rec = d["record"]
        if field.startswith("row:"):
            _, i, col = field.split(":")
            old = rec["rows"][int(i)].get(col)
            rec["rows"][int(i)][col] = new_value
        else:
            old = rec["fields"].get(field, {}).get("value")
            rec["fields"][field] = {"value": new_value, "raw": str(new_value), "conf": 100.0, "corrected_by": actor}
        self._log(actor, "corrected", doc_id, {"field": field, "old": old, "new": new_value, "reason": reason})
        self._correctors(doc_id, add=actor)
        return self._validate_and_route(doc_id, rec, actor)

    def manual_entry(self, doc_id: str, record: dict, actor: str, reason: str):
        """Key in the whole record by hand (unknown layout, unreadable table). The OCR record stays in the log."""
        d = self.get(doc_id)
        if d["status"] not in ("data_review", "quality_decision"):
            raise WorkflowError(f"{doc_id} is {d['status']}; manual entry only during review")
        if not reason.strip():
            raise WorkflowError("manual entry needs a reason")
        self._log(actor, "manual_entry", doc_id, {"reason": reason, "ocr_record": d["record"], "new_record": record})
        self._correctors(doc_id, add=actor)
        return self._validate_and_route(doc_id, record, actor)

    def clear(self, doc_id: str, code: str, field: str, actor: str, reason: str):
        """Accept an exception as not a problem (e.g. the low-confidence value was checked and is right)."""
        d = self.get(doc_id)
        sev = load()["exceptions"][code]["severity"]
        if sev != "data":
            raise WorkflowError(f"{code} is a {sev} exception; it's resolved by a decision, not cleared")
        if not reason.strip():
            raise WorkflowError("clearing needs a reason")
        val = d["validation"]
        val["cleared"] = sorted(set(val.get("cleared", [])) | {f"{code}|{field}"})
        self._set(doc_id, validation=val)
        self._log(actor, "exception_cleared", doc_id, {"code": code, "field": field, "reason": reason})
        self._correctors(doc_id, add=actor)
        return self._validate_and_route(doc_id, d["record"], actor)

    def _correctors(self, doc_id, add=None) -> set[str]:
        ev = self.audit.events(doc_id)
        s = {e["actor"] for e in ev if e["action"] in ("corrected", "exception_cleared", "manual_entry")}
        return s | ({add} if add else set())

    def decide(self, doc_id: str, decision: str, actor: str, comment: str, deviation_no: str = ""):
        """Quality engineer's lot decision: accept, reject or conditional (needs a deviation number + QM approval)."""
        d = self.get(doc_id)
        if d["status"] != "quality_decision":
            raise WorkflowError(f"{doc_id} is {d['status']}, not waiting for a quality decision")
        open_data = [e for e in d["validation"]["open"] if e["severity"] == "data"]
        if open_data:
            raise WorkflowError("data exceptions are still open: " + ", ".join(e["code"] for e in open_data))
        if actor in self._correctors(doc_id):
            raise WorkflowError("four-eyes: the person who corrected this document's data can't decide on the lot")
        if decision not in ("accept", "reject", "conditional"):
            raise WorkflowError(f"unknown decision {decision}")
        if decision == "accept" and d["record"] and any(c.get("computed") == "nok" or c.get("stated") == "nok"
                                                         for c in d["validation"]["characteristics"]):
            raise WorkflowError("a lot with NOK characteristics can only be rejected or released conditionally")
        if decision == "conditional" and not deviation_no:
            raise WorkflowError("a conditional release needs a deviation number")
        self._log(actor, "quality_decision", doc_id, {"decision": decision, "comment": comment,
                                                              "deviation_no": deviation_no})
        if decision == "conditional":
            self._set(doc_id, status="qm_approval", decision=decision, decided_by=actor, deviation_no=deviation_no)
            return "qm_approval"
        self._set(doc_id, status="booked", decision=decision, decided_by=actor, booked_at=self._now())
        self._log(actor, "booked", doc_id, {"decision": decision})
        return "booked"

    def approve_conditional(self, doc_id: str, actor: str, approve: bool, comment: str):
        d = self.get(doc_id)
        if d["status"] != "qm_approval":
            raise WorkflowError(f"{doc_id} is {d['status']}, not waiting for QM approval")
        if actor == d["decided_by"] or actor in self._correctors(doc_id):
            raise WorkflowError("four-eyes: the QM approval must come from someone else")
        self._log(actor, "qm_approval", doc_id, {"approved": approve, "comment": comment})
        if approve:
            self._set(doc_id, status="booked", booked_at=self._now())
            self._log(actor, "booked", doc_id, {"decision": "conditional", "deviation_no": d["deviation_no"]})
            return "booked"
        self._set(doc_id, status="quality_decision", decision=None, decided_by=None, deviation_no=None)
        return "quality_decision"

    def supplier_resubmitted(self, doc_id: str, new_file: str | Path, received: date, actor: str = "mailbox") -> str:
        """The supplier sent a readable version: the old document is superseded and the new one processed."""
        d = self.get(doc_id)
        if d["status"] != "supplier_request":
            raise WorkflowError(f"{doc_id} is {d['status']}")
        new_id = self.ingest(new_file, received, actor=actor)
        self._set(doc_id, status="superseded")
        self._log(actor, "superseded", doc_id, {"by": new_id})
        return new_id

    def retry_failed(self, actor: str = "scheduler") -> list[str]:
        return [self.process(r["doc_id"], actor) for r in self.queue("failed")]


def _ex_key(e: dict) -> str:
    return f"{e['code']}|{e['field']}"


def record_from_json(j: dict) -> extract.Record:
    fields = {}
    for k, v in j["fields"].items():
        val = v["value"]
        if k == "inspection_date" and isinstance(val, str):
            try:
                val = date.fromisoformat(val)
            except ValueError:
                pass
        fields[k] = extract.Value(val, v.get("raw", ""), v.get("conf", 0.0))
    return extract.Record(fields, j["rows"], j["page_conf"], j["source"], j["table_found"])
