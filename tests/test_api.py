from fastapi.testclient import TestClient

from qra.api import app

client = TestClient(app)


def test_process_and_grounding(make_doc, monkeypatch):
    monkeypatch.delenv("QRA_API_KEY", raising=False)
    p, gt = make_doc("C", seed=5, nok=False)
    r = client.post("/process", files={"file": ("r.pdf", p.read_bytes(), "application/pdf")},
                    data={"received": "2026-09-14", "seen_report_nos": ""})
    assert r.status_code == 200
    body = r.json()
    assert body["validation"]["queue"] == "auto_approved"
    assert body["summary"]["source"] == "template"
    g = client.post("/grounding-check", json={"summary": body["summary"]["text"] + " Lot L999999 rejected.",
                                              "canonical": body["validation"]["canonical"],
                                              "characteristics": body["validation"]["characteristics"]}).json()
    assert not g["ok"] and g["problems"]


def test_rejects_bad_files_and_needs_key(monkeypatch):
    monkeypatch.delenv("QRA_API_KEY", raising=False)
    assert client.post("/process", files={"file": ("x.exe", b"MZ", "application/octet-stream")},
                       data={"received": "2026-09-14"}).status_code == 415
    monkeypatch.setenv("QRA_API_KEY", "k")
    assert client.get("/audit/verify").status_code == 401
