"""Load the quality policy (config/quality_policy.yaml)."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=4)
def load(path: str | None = None) -> dict:
    p = Path(path or os.environ.get("QRA_POLICY", ROOT / "config" / "quality_policy.yaml"))
    pol = yaml.safe_load(p.read_text(encoding="utf-8"))
    missing = [k for k in pol["validation"]["required_fields"] if k not in pol["labels"]]
    if missing:
        raise ValueError(f"required fields without labels: {missing}")
    return pol
