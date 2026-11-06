import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qra import docgen  # noqa: E402


@pytest.fixture(scope="session")
def master(tmp_path_factory):
    """The same master data the repo ships (generated with the generator's seed), written to a temp folder."""
    d = tmp_path_factory.mktemp("master")
    old = docgen.MASTER
    docgen.MASTER = d
    try:
        rng = np.random.default_rng(11)
        m = docgen.build_master(rng)
    finally:
        docgen.MASTER = old
    shipped = (Path(__file__).resolve().parents[1] / "data" / "master" / "parts.csv").read_text(encoding="utf-8")
    assert (d / "parts.csv").read_text(encoding="utf-8") == shipped, "master data drifted from the generator"
    return m


@pytest.fixture
def make_doc(master, tmp_path):
    """make_doc(layout, errors=[...], seed=..., quality='digital') -> (pdf path, ground truth)"""
    def _make(layout="A", errors=(), seed=1, quality="digital", nok=None):
        rng = np.random.default_rng(seed)
        old = dict(docgen.ERROR_RATES)
        docgen.ERROR_RATES.update({k: (1.0 if k in errors else 0.0) for k in docgen.ERROR_RATES})
        try:
            for _ in range(200):
                rep = docgen.make_report(1, rng, master, date(2026, 9, 14), [])
                if nok is None or rep["true_nok"] == nok:
                    break
        finally:
            docgen.ERROR_RATES.clear()
            docgen.ERROR_RATES.update(old)
        rep["layout"], rep["quality"] = layout, quality
        p = tmp_path / f"doc-{layout}-{seed}-{quality}.pdf"
        docgen.render_pdf(rep, layout, p)
        docgen.degrade(p, quality, rng)
        (tmp_path / (p.stem + ".json")).write_text(json.dumps(rep))
        return p, rep
    return _make
