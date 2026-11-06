"""SharePoint structure for the Microsoft 365 build, generated from the policy so codes and statuses stay in sync.

    python -m qra.sharepoint       # -> power-platform/sharepoint/list-schema.json (read by provision.ps1)
"""
from __future__ import annotations

import json

from .policy import ROOT, load

OUT = ROOT / "power-platform" / "sharepoint" / "list-schema.json"
STATUSES = ["received", "processed", "booked", "data_review", "quality_decision", "qm_approval", "supplier_request",
            "failed", "dead_letter", "superseded"]


def build() -> dict:
    pol = load()
    F = lambda n, d, t, **kw: {"name": n, "display": d, "type": t, **kw}  # noqa: E731
    docs = [
        F("DocId", "Document ID", "Text", required=True, indexed=True), F("Received", "Received", "DateTime", required=True),
        F("FileSha256", "File SHA-256", "Text", indexed=True),
        F("Status", "Status", "Choice", choices=STATUSES, required=True, indexed=True),
        F("Attempts", "Processing attempts", "Number"),
        F("SupplierNo", "Supplier no.", "Text", indexed=True), F("SupplierName", "Supplier", "Text"),
        F("PartNo", "Part no.", "Text", indexed=True), F("PartName", "Part name", "Text"),
        F("ReportNo", "Supplier report no.", "Text", indexed=True), F("LotNo", "Lot no.", "Text"),
        F("LotSize", "Lot size", "Number"), F("SampleSize", "Sample size", "Number"),
        F("ReportDecision", "Decision on the report", "Choice", choices=["accept", "reject", "conditional"]),
        F("NokCount", "NOK characteristics", "Number"), F("PageConfidence", "OCR confidence", "Number"),
        F("OpenExceptions", "Open exceptions", "Note"),
        F("ExceptionCodes", "Exception codes", "MultiChoice", choices=list(pol["exceptions"])),
        F("Summary", "Summary", "Note"), F("SummarySource", "Summary written by", "Choice", choices=["copilot", "template"]),
        F("RecordJson", "Extracted record (JSON)", "Note"), F("ValidationJson", "Validation (JSON)", "Note"),
        F("Decision", "Lot decision", "Choice", choices=["accept", "reject", "conditional"]),
        F("DeviationNo", "Deviation no.", "Text"), F("DecidedBy", "Decided by", "User"),
        F("QmApprovedBy", "QM approval by", "User"), F("BookedAt", "Booked at", "DateTime"),
    ]
    audit = [F("Seq", "Seq", "Number", required=True, indexed=True), F("At", "At", "DateTime", required=True),
             F("Actor", "Actor", "Text", required=True), F("Action", "Action", "Text", required=True),
             F("DocId", "Document ID", "Text", indexed=True), F("Payload", "Payload (JSON)", "Note"),
             F("PrevHash", "Previous hash", "Text"), F("Hash", "Hash", "Text")]
    dead = [F("DocId", "Document ID", "Text", required=True), F("FileLink", "File", "URL"),
            F("Error", "Error", "Note"), F("Attempts", "Attempts", "Number"), F("FlowRunUrl", "Flow run", "URL")]
    return {"policy_version": pol["version"],
            "libraries": [{"title": "Inspection Reports Inbox", "url": "InspectionInbox",
                           "note": "suppliers' reports arrive here (from the shared mailbox flow or the supplier portal)"},
                          {"title": "Quality Reports", "url": "QualityReports", "note": "weekly PDF reports"}],
            "lists": [{"title": "Inspection Documents", "url": "Lists/InspectionDocuments", "versioning": True, "fields": docs},
                      {"title": "Inspection Audit Log", "url": "Lists/InspectionAuditLog", "versioning": True, "fields": audit,
                       "permissions": "break inheritance: flow account Add Items only, everyone else Read"},
                      {"title": "Inspection Dead Letter", "url": "Lists/InspectionDeadLetter", "versioning": False, "fields": dead}]}


def main():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(build(), indent=1, ensure_ascii=False), encoding="utf-8")
    print(OUT)


if __name__ == "__main__":
    main()
