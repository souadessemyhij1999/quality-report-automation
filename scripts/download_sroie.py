"""Download the SROIE receipts (images, word boxes, key fields) used for the real-scan check.

    python scripts/download_sroie.py

From the cleaned copy in github.com/zzzDavid/ICDAR-2019-SROIE (the data/ folder), pinned to one commit. The receipts
come from the ICDAR 2019 Robust Reading Challenge on Scanned Receipts OCR and Information Extraction; use them for
research and evaluation only. Files are read as images, CSV and JSON; nothing is executed.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = "https://github.com/zzzDavid/ICDAR-2019-SROIE"
COMMIT = "27be4271b251c256f695acbade9a801bffe85994"
OUT = Path(__file__).resolve().parents[1] / "data" / "raw" / "sroie"
# hash over the sorted (name, sha256) list of the 626 key files, to notice an upstream change
KEYS_DIGEST = "546d3d3b82d7f130df0a5a7f9cddd3b6d5b11810b4537bd731ec28ee0afad622"


def main():
    if (OUT / "img").exists() and len(list((OUT / "img").glob("*.jpg"))) >= 600:
        print("already there:", OUT)
        return
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", "-q", REPO, td], check=True)
        subprocess.run(["git", "-C", td, "sparse-checkout", "set", "--no-cone", "data/*"], check=True)
        subprocess.run(["git", "-C", td, "checkout", "-q", COMMIT], check=True)
        OUT.parent.mkdir(parents=True, exist_ok=True)
        if OUT.exists():
            shutil.rmtree(OUT)
        shutil.copytree(Path(td) / "data", OUT)
    keys = sorted((OUT / "key").glob("*.json"))
    h = hashlib.sha256("".join(f"{k.name}:{hashlib.sha256(k.read_bytes()).hexdigest()}" for k in keys).encode()).hexdigest()
    print(f"ok: {len(list((OUT / 'img').glob('*.jpg')))} images, {len(keys)} key files, key digest {h}")
    if h != KEYS_DIGEST:
        sys.exit(f"key files differ from the pinned version ({h}); not using them")


if __name__ == "__main__":
    main()
