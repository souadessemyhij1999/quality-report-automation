"""Download the Tesseract LSTM 'fast' models for English and German into data/tessdata (pinned, checksummed).

    python scripts/download_tessdata.py
"""
import hashlib
import sys
import urllib.request
from pathlib import Path

BASE = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0"
FILES = {"eng.traineddata": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
         "deu.traineddata": "19d219bbb6672c869d20a9636c6816a81eb9a71796cb93ebe0cb1530e2cdb22d"}
OUT = Path(__file__).resolve().parents[1] / "data" / "tessdata"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for name, sha in FILES.items():
        p = OUT / name
        if p.exists() and hashlib.sha256(p.read_bytes()).hexdigest() == sha:
            continue
        with urllib.request.urlopen(f"{BASE}/{name}", timeout=120) as r:  # noqa: S310 (fixed https URL)
            p.write_bytes(r.read())
        if hashlib.sha256(p.read_bytes()).hexdigest() != sha:
            p.unlink()
            sys.exit(f"checksum mismatch for {name}")
        print("ok", p)


if __name__ == "__main__":
    main()
