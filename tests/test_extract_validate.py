from datetime import date

import pytest

from qra import extract, ocr, score
from qra.validate import iso_required, validate

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.mark.parametrize("layout", ["A", "B", "C"])
def test_born_digital_reports_are_read_exactly(make_doc, layout):
    p, gt = make_doc(layout, seed=3)
    rec = extract.extract(ocr.read(p)).to_json()
    assert all(score.field_hits(rec, gt).values()), score.field_hits(rec, gt)
    assert all(h["values"] and h["result"] for h in score.row_hits(rec, gt))


def test_unknown_layout_goes_to_a_person(make_doc):
    p, gt = make_doc("D", seed=3)
    res = validate(extract.extract(ocr.read(p)), date(2026, 9, 14))
    assert res.queue != "auto_approved" and "UNKNOWN_FORMAT" in res.codes


def test_clean_ok_report_is_booked(make_doc):
    p, gt = make_doc("A", seed=5, nok=False)
    res = validate(extract.extract(ocr.read(p)), date(2026, 9, 14))
    assert res.queue == "auto_approved", res.codes
    assert res.canonical["supplier_name"] == gt["fields"]["supplier_name"]


@pytest.mark.parametrize("error,code", [("result_wrong", "RESULT_CONTRADICTS_VALUES"),
                                        ("sample_too_small", "SAMPLE_TOO_SMALL"),
                                        ("outdated_revision", "OUTDATED_REVISION"),
                                        ("decision_inconsistent", "DECISION_INCONSISTENT"),
                                        ("part_not_from_supplier", "PART_NOT_FROM_SUPPLIER")])
def test_supplier_mistakes_are_caught(make_doc, error, code):
    p, gt = make_doc("B", errors=[error], seed=7)
    res = validate(extract.extract(ocr.read(p)), date(2026, 9, 14))
    assert code in res.codes and res.queue != "auto_approved"


def test_nok_lot_needs_a_quality_decision(make_doc):
    p, gt = make_doc("C", seed=2, nok=True)
    res = validate(extract.extract(ocr.read(p)), date(2026, 9, 14))
    assert "NOK_LOT" in res.codes and res.queue in ("quality_decision", "data_review")


def test_duplicate_report_number(make_doc):
    p, gt = make_doc("A", seed=9, nok=False)
    rec = extract.extract(ocr.read(p))
    assert "DUPLICATE_REPORT" in validate(rec, date(2026, 9, 14), {gt["fields"]["report_no"]}).codes


def test_iso_2859_table():
    assert iso_required(80) == ("E", 13)
    assert iso_required(281) == ("H", 50)
    assert iso_required(1200) == ("J", 80)
    assert iso_required(1201) == ("K", 125)


def test_number_and_date_parsing():
    assert extract.num("12,345") == 12.345 and extract.num("-0,02") == -0.02 and extract.num("abc") is None
    assert extract.parse_date("14.09.2026") == date(2026, 9, 14) == extract.parse_date("2026-09-14")
    assert extract.result_of("n.i.O.", extract.load()) == "nok" and extract.result_of("1.0.", extract.load()) == "ok"


@pytest.mark.slow
def test_clean_scan_is_read(make_doc):
    p, gt = make_doc("A", seed=4, quality="scan_clean")
    rec = extract.extract(ocr.read(p)).to_json()
    hits = score.field_hits(rec, gt)
    assert sum(hits.values()) >= len(hits) - 2, hits
