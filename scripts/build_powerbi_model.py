"""Generate the Power BI semantic model (TMDL, PBIP format) from the exported CSVs.

    python -m qra.export && python scripts/build_powerbi_model.py

Writes power-platform/power-bi/IncomingQuality.SemanticModel (tables, relationships, DAX measures), a blank report
shell, and expected_measures.json with the same numbers computed in pandas, to check the model after opening it.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
EXPORTS = ROOT / "exports"
OUT = ROOT / "power-platform" / "power-bi"
SM = OUT / "IncomingQuality.SemanticModel"
RP = OUT / "IncomingQuality.Report"
TABLES = {"Documents": "documents.csv", "Characteristics": "characteristics.csv", "Exceptions": "exceptions.csv",
          "Audit": "audit.csv", "Suppliers": "suppliers.csv"}
DATE_COLS = {"received", "week"}
TEXT_COLS = {"supplier_no", "lot_no", "part_no", "doc_id"}
MEASURES = {
    "Documents": [
        ("Reports", "COUNTROWS ( Documents )", "0"),
        ("Booked", "CALCULATE ( [Reports], Documents[status] = \"booked\" )", "0"),
        ("Straight-through %", "DIVIDE ( CALCULATE ( [Reports], Documents[straight_through] = TRUE () ), [Reports] )", "0%"),
        ("Rejected", "CALCULATE ( [Reports], Documents[decision] = \"reject\" )", "0"),
        ("Under deviation", "CALCULATE ( [Reports], Documents[decision] = \"conditional\" )", "0"),
        ("Rejection rate %", "DIVIDE ( [Rejected] + [Under deviation], [Booked] )", "0%"),
        ("Open", "CALCULATE ( [Reports], Documents[status] <> \"booked\" )", "0"),
        ("Median hours to book", "CALCULATE ( MEDIAN ( Documents[hours_to_book] ), Documents[straight_through] = FALSE () )", "0.0"),
        ("Exceptions per report", "DIVIDE ( SUM ( Documents[exception_count] ), [Reports] )", "0.00"),
    ],
    "Characteristics": [
        ("Characteristics checked", "COUNTROWS ( Characteristics )", "0"),
        ("NOK characteristics", "CALCULATE ( [Characteristics checked], Characteristics[nok] = TRUE () )", "0"),
        ("NOK per 100 characteristics", "DIVIDE ( [NOK characteristics], [Characteristics checked] ) * 100", "0.0"),
    ],
}
RELATIONSHIPS = [("Characteristics", "doc_id", "Documents", "doc_id", True),
                 ("Exceptions", "doc_id", "Documents", "doc_id", True),
                 ("Audit", "doc_id", "Documents", "doc_id", False),
                 ("Documents", "supplier_no", "Suppliers", "supplier_no", True)]


def tag(*p):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "qra/" + "/".join(p)))


def m_type(name, s):
    if name in TEXT_COLS:
        return "type text", "string", None
    if name in DATE_COLS:
        return "type date", "dateTime", "yyyy-mm-dd"
    if s.dropna().isin([True, False, "True", "False"]).all() and s.notna().any():
        return "type logical", "boolean", None
    if pd.api.types.is_integer_dtype(s):
        return "Int64.Type", "int64", None
    if pd.api.types.is_float_dtype(s):
        return "type number", "double", None
    return "type text", "string", None


def table_tmdl(name, csv):
    df = pd.read_csv(EXPORTS / csv, dtype={c: str for c in TEXT_COLS})
    lines, types = [f"table {name}", f"\tlineageTag: {tag(name)}", ""], []
    for c in df.columns:
        mt, dt, fmt = m_type(c, df[c])
        types.append(f'{{"{c}", {mt}}}')
        lines += [f"\tcolumn {c}", f"\t\tdataType: {dt}"] + ([f"\t\tformatString: {fmt}"] if fmt else []) + [
            f"\t\tlineageTag: {tag(name, c)}", "\t\tsummarizeBy: none", f"\t\tsourceColumn: {c}", ""]
    for m, expr, fmt in MEASURES.get(name, []):
        lines += [f"\tmeasure '{m}' = {expr}", f"\t\tformatString: {fmt}", f"\t\tlineageTag: {tag(name, 'm', m)}", ""]
    src = f'Csv.Document(File.Contents(ExportFolder & "{csv}"), [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv])'
    lines += [f"\tpartition {name} = m", "\t\tmode: import", "\t\tsource =", "\t\t\t\tlet",
              f"\t\t\t\t    Source = {src},", "\t\t\t\t    Promoted = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),",
              f"\t\t\t\t    Typed = Table.TransformColumnTypes(Promoted, {{{', '.join(types)}}}, \"en-US\")",
              "\t\t\t\tin", "\t\t\t\t    Typed", ""]
    return "\n".join(lines)


def expected():
    d = pd.read_csv(EXPORTS / "documents.csv")
    c = pd.read_csv(EXPORTS / "characteristics.csv")
    b = d[d.status == "booked"]
    return {"Reports": len(d), "Booked": len(b), "Straight-through %": round(float(d.straight_through.mean()), 3),
            "Rejected": int((d.decision == "reject").sum()), "Under deviation": int((d.decision == "conditional").sum()),
            "Rejection rate %": round(float(d.decision.isin(["reject", "conditional"]).sum() / len(b)), 3),
            "Open": int((d.status != "booked").sum()),
            "Median hours to book": round(float(d[~d.straight_through].hours_to_book.median()), 1),
            "NOK per 100 characteristics": round(float(c.nok.mean() * 100), 1)}


def main():
    (SM / "definition" / "tables").mkdir(parents=True, exist_ok=True)
    (SM / "definition.pbism").write_text(json.dumps({"version": "4.0", "settings": {}}, indent=2))
    (SM / "definition" / "database.tmdl").write_text("database\n\tcompatibilityLevel: 1567\n\n")
    (SM / "definition" / "model.tmdl").write_text(
        "model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n\tsourceQueryCulture: en-US\n"
        "\tdataAccessOptions\n\t\tlegacyRedirects\n\t\treturnErrorValuesAsNull\n\n"
        + "".join(f"ref table {t}\n" for t in TABLES) + "\nref expression ExportFolder\n")
    (SM / "definition" / "expressions.tmdl").write_text(
        'expression ExportFolder = "C:\\qra\\exports\\" meta [IsParameterQuery = true, Type = "Text", '
        f'IsParameterQueryRequired = true]\n\tlineageTag: {tag("ExportFolder")}\n\n\tannotation PBI_ResultType = Text\n\n')
    for n, csv in TABLES.items():
        (SM / "definition" / "tables" / f"{n}.tmdl").write_text(table_tmdl(n, csv))
    rel = []
    for ft, fc, tt, tc, active in RELATIONSHIPS:
        rel += [f"relationship {tag('rel', ft, fc, tt, tc)}", f"\tfromColumn: {ft}.{fc}", f"\ttoColumn: {tt}.{tc}"]
        rel += ([] if active else ["\tisActive: false"]) + [""]
    (SM / "definition" / "relationships.tmdl").write_text("\n".join(rel))
    RP.mkdir(parents=True, exist_ok=True)
    (RP / "definition.pbir").write_text(json.dumps({"version": "4.0", "datasetReference": {
        "byPath": {"path": "../IncomingQuality.SemanticModel"}}}, indent=2))
    (RP / "report.json").write_text(json.dumps({"config": json.dumps({"version": "5.43", "themeCollection": {}}),
        "layoutOptimization": 0, "resourcePackages": [], "sections": [{"name": "Overview", "displayName": "Incoming quality",
        "displayOption": 1, "width": 1280, "height": 720, "config": "{}", "filters": "[]", "visualContainers": []}]}, indent=2))
    (OUT / "IncomingQuality.pbip").write_text(json.dumps({"version": "1.0", "artifacts": [{"report": {
        "path": "IncomingQuality.Report"}}], "settings": {"enableAutoRecovery": True}}, indent=2))
    (OUT / "expected_measures.json").write_text(json.dumps(expected(), indent=1))
    print("wrote", SM)


if __name__ == "__main__":
    main()
