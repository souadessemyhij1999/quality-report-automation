import sqlite3
from datetime import date

import pytest

from qra.audit import AuditLog
from qra.summarize import grounding_check, template_summary
from qra.validate import validate
from qra.workflow import Workflow, WorkflowError


@pytest.fixture
def wf(tmp_path):
    return Workflow(tmp_path / "wf.db")


def test_straight_through_and_duplicate_file(wf, make_doc):
    p, gt = make_doc("A", seed=5, nok=False)
    d = wf.ingest(p, date(2026, 9, 14))
    assert wf.process(d) == "booked"
    assert wf.ingest(p, date(2026, 9, 15)) == d            # same file again is not processed twice
    assert [e["action"] for e in wf.audit.events(d)][-1] == "duplicate_file_ignored"


def test_correction_keeps_the_old_value(wf, make_doc):
    p, gt = make_doc("A", errors=["missing_field"], seed=11, nok=False)
    d = wf.ingest(p, date(2026, 9, 14))
    assert wf.process(d) == "data_review"
    with pytest.raises(WorkflowError):
        wf.correct(d, "inspector", "X", "anna", reason=" ")      # no reason, no correction
    missing = [e for e in wf.get(d)["validation"]["open"] if e["code"] == "MISSING_FIELD"][0]["field"]
    wf.correct(d, missing, {"lot_no": "L123456", "inspector": "J. Becker", "po_no": "4512345678",
                            "sample_size": gt["fields"].get("sample_size") or 13}.get(missing, "x"), "anna", "from supplier mail")
    ev = [e for e in wf.audit.events(d) if e["action"] == "corrected"][0]
    assert ev["payload"]["old"] is None and ev["actor"] == "anna"


def test_four_eyes_and_conditional_release(wf, make_doc):
    p, gt = make_doc("B", errors=["result_wrong"], seed=7)
    d = wf.ingest(p, date(2026, 9, 14))
    st = wf.process(d)
    if st == "data_review":                               # clear data points first (e.g. PO format)
        for e in wf.get(d)["validation"]["open"]:
            if e["severity"] == "data":
                wf.clear(d, e["code"], e["field"], "anna", "checked")
    assert wf.get(d)["status"] == "quality_decision"
    if "anna" in wf._correctors(d):
        with pytest.raises(WorkflowError):
            wf.decide(d, "reject", "anna", "corrected it myself")
    with pytest.raises(WorkflowError):
        wf.decide(d, "accept", "ben", "looks fine")        # NOK characteristics can't be accepted
    with pytest.raises(WorkflowError):
        wf.decide(d, "conditional", "ben", "ok", deviation_no="")
    assert wf.decide(d, "conditional", "ben", "sorting", deviation_no="DEV-2026-101") == "qm_approval"
    with pytest.raises(WorkflowError):
        wf.approve_conditional(d, "ben", True, "self-approval")
    assert wf.approve_conditional(d, "carla", True, "ok") == "booked"
    assert wf.audit.verify() == (True, None)


def test_processing_failures_end_in_dead_letter(tmp_path, make_doc):
    def broken(path):
        raise OSError("scanner share offline")
    w = Workflow(tmp_path / "x.db", read=broken)
    p, _ = make_doc("A", seed=1)
    d = w.ingest(p, date(2026, 9, 14))
    assert [w.process(d) for _ in range(3)] == ["failed", "failed", "dead_letter"]


def test_audit_chain_detects_tampering(tmp_path):
    con = sqlite3.connect(tmp_path / "a.db", isolation_level=None)
    log = AuditLog(con)
    for i in range(5):
        log.append("u", "a", f"D{i}", {"i": i})
    assert log.verify() == (True, None)
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("update audit set actor = 'x' where seq = 2")
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("delete from audit where seq = 2")
    con.execute("drop trigger audit_no_update")
    con.execute("update audit set payload = '{\"i\": 99}' where seq = 3")
    assert log.verify() == (False, 3)


def test_grounding(make_doc):
    from qra import extract, ocr
    p, gt = make_doc("A", seed=2, nok=True)
    res = validate(extract.extract(ocr.read(p)), date(2026, 9, 14))
    s = template_summary(res.canonical, res.characteristics, [])
    assert grounding_check(s, res.canonical, res.characteristics) == []
    assert grounding_check(s + " All characteristics within tolerance.", res.canonical, res.characteristics)
    assert grounding_check(s.replace(res.canonical["lot_no"], "L000001"), res.canonical, res.characteristics)
    assert grounding_check(s + " Spring force at 25 mm out of tolerance." if "Spring" not in s else s + " Hardness out of tolerance.",
                           res.canonical, res.characteristics)
