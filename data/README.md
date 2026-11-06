# Data

| folder / file | what | where it comes from | in git |
|---|---|---|---|
| `master/` | supplier master, part master with current drawing revision, inspection plans (characteristics, nominal, tolerances, critical flag), approved sources | `python -m qra.docgen` (seed 11) | yes |
| `docs/` | 400 synthetic incoming-inspection reports (PDF) with one ground-truth JSON each | `python -m qra.docgen` | no (regenerated, about 3 minutes) |
| `tessdata/` | Tesseract 4 LSTM "fast" models, English and German | `python scripts/download_tessdata.py`, pinned to tag 4.1.0 of tesseract-ocr/tessdata_fast, SHA-256 checked | no |
| `raw/sroie/` | 626 scanned receipts from ICDAR 2019 SROIE: images, word boxes, key fields | `python scripts/download_sroie.py`, cleaned copy from github.com/zzzDavid/ICDAR-2019-SROIE at a pinned commit, checksum over the key files | no |
| `cache/`, `cache_sroie/` | OCR output as JSON (words, boxes, confidences), so evaluation runs don't repeat the OCR | `python -m qra.cache`, `python -m qra.sroie` | no |
| `workflow.db` | the demo's 16 weeks of operations: documents, decisions, audit log | `python -m qra.demo` | no |

## The synthetic reports

The suppliers, people, part numbers and measurements are all invented. Each report is an incoming-goods inspection
report for one lot:

* a header: report no., supplier, part, drawing revision, PO, lot, lot size, sample size, date, inspector
* a table of characteristics: nominal, tolerances, measured min/max, OK/NOK
* the lot decision and any remarks

Suppliers have different process capabilities. The measurements are drawn from those, so one supplier (Ferro
Lusitana) produces most of the nonconforming lots, as one weak supplier usually does.

**Layouts:**

* **A:** English, boxed grid
* **B:** German. Uses decimal commas, `i.O./n.i.O.` and `OT/UT` for upper/lower tolerance.
* **C:** English. A key: value list, with the tolerance written as `+0.05/-0.02` and one measured value.
* **D:** a format with different labels and columns ("Vendor", "Item No.", "Specification", "Actual"). D was added
  after the extractor was written, to show what happens when a new supplier sends a new format.

**Input quality:**

* born-digital PDF (29%)
* clean 300 dpi scan
* degraded 200 dpi scan: skew up to 1.5°, noise, blur, JPEG
* bad 150 dpi scan: skew up to 3.5°, low contrast, heavy JPEG

**Injected document errors.** These are the supplier mistakes a careful goods-receipt clerk is paid to notice:

* a value out of tolerance marked OK
* a sample smaller than ISO 2859-1 requires
* an outdated drawing revision
* a missing required field
* a lot accepted with a NOK characteristic and no deviation number
* a reused report number
* a part the supplier isn't approved for

## SROIE

SROIE is the ICDAR 2019 Robust Reading Challenge on Scanned Receipts OCR and Information Extraction. The receipts are
real scans of shop receipts from Malaysia. I use them only to measure how the OCR layer and confidence-based routing
behave on real paper, and the dataset is meant for research and evaluation. The repo doesn't contain the images; the
script downloads them. The first 40 receipts (by file name) were used to choose the OCR settings for receipts.
Results are reported on the other 586.

The code in the zzzDavid repository is MIT-licensed. The receipts themselves come from the ICDAR competition.
