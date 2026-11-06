"""Inspection-report review app: queues, side-by-side review, decisions, dashboard, audit log.

    streamlit run app/streamlit_app.py

The local stand-in for the Power Apps review screen and the Power BI dashboard. It works on data/workflow.db
(built by `python -m qra.demo`) through the same Workflow class the API and the tests use.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from qra import extract  # noqa: E402
from qra.cache import cached_read  # noqa: E402
from qra.policy import load  # noqa: E402
from qra.reports import QUEUE_NAMES, frames, weekly_html  # noqa: E402
from qra.workflow import DB, Workflow, WorkflowError  # noqa: E402

st.set_page_config(page_title="Inspection reports", page_icon="🔎", layout="wide")
POL = load()
PEOPLE = {"A. Keller (data steward)": "A. Keller", "M. Yilmaz (data steward)": "M. Yilmaz",
          "S. Brandt (quality engineer)": "S. Brandt", "T. Okafor (quality engineer)": "T. Okafor",
          "U. Richter (QM head)": "U. Richter"}
SEV_COLOUR = {"blocking": "#c0392b", "quality": "#e07b39", "data": "#2a6fbb"}


@st.cache_resource
def wf() -> Workflow:
    return Workflow(DB, read=cached_read)


def today() -> date:
    return st.session_state.get("today", date(2026, 10, 30))


def page_image(path: str, dpi: int = 110) -> Image.Image:
    key = f"img::{path}"
    if key not in st.session_state:
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["pdftoppm", "-r", str(dpi), "-png", "-singlefile", path, f"{td}/p"], check=True)
            st.session_state[key] = Image.open(f"{td}/p.png").convert("RGB").copy()
    return st.session_state[key]


def boxed(path: str, fields_to_mark: dict[str, str]) -> Image.Image:
    """The page with boxes around the words behind each flagged field (OCR coordinates are in PDF points)."""
    im = page_image(path).copy()
    s = im.width / 595.0
    rec = extract.extract(cached_read(path))
    d = ImageDraw.Draw(im)
    for f, colour in fields_to_mark.items():
        v = rec.fields.get(f)
        b = v.box() if v else None
        if b:
            d.rectangle([b[0] * s - 3, b[1] * s - 3, b[2] * s + 3, b[3] * s + 3], outline=colour, width=3)
    return im


# ======================================================================================================== queues ==
def page_queues():
    st.title("Inspection reports")
    q = pd.DataFrame(wf().queue())
    q = q[q.status != "superseded"]
    c = st.columns(6)
    for col, (s, label) in zip(c, [("booked", "Booked"), ("data_review", "Data check"),
                                   ("quality_decision", "Quality decision"), ("qm_approval", "QM approval"),
                                   ("supplier_request", "Waiting for supplier"), ("dead_letter", "Dead letter")]):
        col.metric(label, int((q.status == s).sum()))
    open_ = q[~q.status.isin(["booked"])].copy()
    if open_.empty:
        st.success("Nothing waiting.")
        return
    sla = POL["approvals"]["sla_hours"]
    open_["waiting for"] = open_.status.map(QUEUE_NAMES)
    open_["age (h)"] = ((pd.Timestamp(today()) + pd.Timedelta(hours=18) - pd.to_datetime(open_.received))
                        .dt.total_seconds() / 3600).astype(int)
    open_["SLA (h)"] = open_.status.map(lambda s: sla.get(s, 24))
    st.subheader("Open documents, oldest first")
    st.dataframe(open_.sort_values("age (h)", ascending=False)[["doc_id", "waiting for", "received", "age (h)", "SLA (h)"]],
                 hide_index=True, use_container_width=True)
    pick = st.selectbox("Open in review", open_.doc_id.tolist())
    if st.button("Review this document", type="primary"):
        st.session_state["doc"] = pick
        st.session_state["page"] = "Review"
        st.rerun()


# ======================================================================================================== review ==
def page_review():
    w = wf()
    docs = [r["doc_id"] for r in w.queue() if r["status"] != "superseded"]
    cur = st.session_state.get("doc", docs[0])
    doc = st.selectbox("Document", docs, index=docs.index(cur) if cur in docs else 0)
    st.session_state["doc"] = doc
    d = w.get(doc)
    val = d["validation"] or {}
    rec = d["record"] or {"fields": {}, "rows": []}
    st.markdown(f"### {doc} · {QUEUE_NAMES.get(d['status'], d['status'])}  \n"
                f"received {d['received']} · OCR confidence {rec.get('page_conf', 0):.0f} · source {rec.get('source', '-')}")
    if d["summary"]:
        src = "Copilot" if d["summary"]["source"] == "llm" else "template"
        st.info(f"**Summary** ({src}): {d['summary']['text']}")
    left, right = st.columns([5, 6])
    open_ex = val.get("open", [])
    marks = {e["field"]: SEV_COLOUR[e["severity"]] for e in open_ex if e["field"] in rec["fields"]}
    with left:
        st.image(boxed(d["file"], marks), use_container_width=True,
                 caption="Boxes: fields with open exceptions (blue data, orange quality)")
    with right:
        if open_ex:
            st.markdown("**Open points**")
            for e in open_ex:
                st.markdown(f"<span style='color:{SEV_COLOUR[e['severity']]}'>●</span> **{e['code']}** "
                            f"{('· ' + e['field']) if e['field'] else ''}: {e['message']}"
                            f"{(' (' + e['detail'] + ')') if e['detail'] else ''}", unsafe_allow_html=True)
        canon = val.get("canonical", {})
        ftab = pd.DataFrame([{"field": k, "read": str((v or {}).get("raw") or ""),
                              "value": "" if (v or {}).get("value") is None else str(v["value"]),
                              "confidence": (v or {}).get("conf"),
                              "master data": str(canon.get(k)) if canon.get(k) not in (None, (v or {}).get("value")) else ""}
                             for k, v in rec["fields"].items()])
        st.dataframe(ftab, hide_index=True, use_container_width=True, height=330,
                     column_config={"confidence": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%.0f")})
        if val.get("characteristics"):
            ct = pd.DataFrame(val["characteristics"])[["char_no", "characteristic", "nominal", "upper_tol", "lower_tol",
                                                        "min", "max", "stated", "computed", "critical"]]
            st.dataframe(ct, hide_index=True, use_container_width=True,
                         column_config={"stated": "on report", "computed": "recomputed"})
    actor = PEOPLE[st.sidebar.selectbox("Acting as", list(PEOPLE))]
    st.divider()
    a, b, c = st.columns(3)
    with a:
        st.markdown("**Correct a field**")
        f = st.selectbox("Field", list(rec["fields"]) + [f"row:{i}:{col}" for i in range(len(rec["rows"]))
                                                        for col in ("min", "max", "result")], key="cf")
        nv = st.text_input("Correct value", key="cv")
        why = st.text_input("Reason", "checked against the original document", key="cr")
        if st.button("Save correction"):
            try:
                v = float(nv.replace(",", ".")) if f.startswith("row:") and f.split(":")[2] in ("min", "max") else \
                    int(nv) if f in ("lot_size", "sample_size") else nv
                st.success(f"→ {w.correct(doc, f, v, actor, why)}")
                st.rerun()
            except (WorkflowError, ValueError) as e:
                st.error(str(e))
    with b:
        st.markdown("**Clear a data exception**")
        data_ex = [e for e in open_ex if e["severity"] == "data"]
        if data_ex:
            k = st.selectbox("Exception", range(len(data_ex)), format_func=lambda i: f"{data_ex[i]['code']} {data_ex[i]['field']}")
            why2 = st.text_input("Why it's fine", key="clr")
            if st.button("Clear"):
                try:
                    st.success(f"→ {w.clear(doc, data_ex[k]['code'], data_ex[k]['field'], actor, why2)}")
                    st.rerun()
                except WorkflowError as e:
                    st.error(str(e))
        else:
            st.caption("No open data exceptions.")
    with c:
        st.markdown("**Decision**")
        if d["status"] == "quality_decision":
            dec = st.radio("Lot decision", ["accept", "reject", "conditional"], horizontal=True)
            dev = st.text_input("Deviation no. (conditional)")
            com = st.text_input("Comment", key="dc")
            if st.button("Decide", type="primary"):
                try:
                    st.success(f"→ {w.decide(doc, dec, actor, com, dev)}")
                    st.rerun()
                except WorkflowError as e:
                    st.error(str(e))
        elif d["status"] == "qm_approval":
            com = st.text_input("Comment", key="qc")
            if st.button("Approve conditional release", type="primary"):
                try:
                    st.success(f"→ {w.approve_conditional(doc, actor, True, com)}")
                    st.rerun()
                except WorkflowError as e:
                    st.error(str(e))
        else:
            st.caption(f"Status: {d['status']}" + (f" · decision {d['decision']} by {d['decided_by']}" if d["decision"] else ""))
    with st.expander("Audit trail of this document"):
        ev = pd.DataFrame(w.audit.events(doc))
        st.dataframe(ev[["seq", "at", "actor", "action", "payload", "hash"]], hide_index=True, use_container_width=True)


# ======================================================================================================== upload ==
def page_upload():
    st.title("Add a report")
    st.caption("In production reports arrive by e-mail or the supplier portal and land in the SharePoint inbox. Here you can drop one in.")
    up = st.file_uploader("Inspection report (PDF or image)", type=["pdf", "png", "jpg", "jpeg", "tif", "tiff"])
    rec_day = st.date_input("Received", today())
    if up and st.button("Process", type="primary"):
        inbox = ROOT / "data" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        p = inbox / Path(up.name).name
        p.write_bytes(up.getvalue())
        doc = wf().ingest(p, rec_day, actor="upload")
        with st.spinner("Reading..."):
            status = wf().process(doc)
        st.success(f"{doc}: {QUEUE_NAMES.get(status, status)}")
        st.session_state["doc"] = doc


# ===================================================================================================== dashboard ==
def page_dashboard():
    st.title("Incoming quality")
    f = frames(DB)
    d = f["docs"]
    d = d[d.status != "superseded"]
    ch = f["chars"]
    bk = d[d.status == "booked"]
    c = st.columns(5)
    c[0].metric("Reports", len(d))
    c[1].metric("Booked without a person", f"{d.straight_through.mean():.0%}")
    c[2].metric("Lots rejected", int((bk.decision == "reject").sum()))
    c[3].metric("Under deviation", int((bk.decision == "conditional").sum()))
    c[4].metric("Open", int((~d.status.isin(["booked"])).sum()))
    left, right = st.columns(2)
    with left:
        tr = d.groupby("week").agg(lots=("doc_id", "size"), stp=("straight_through", "mean")).reset_index()
        rej = bk.groupby("week").decision.apply(lambda x: x.isin(["reject", "conditional"]).sum()).rename("rejected")
        tr = tr.merge(rej, on="week", how="left").fillna(0)
        fig = px.bar(tr, x="week", y=["lots", "rejected"], barmode="overlay", height=300,
                     color_discrete_sequence=["#c9d6ea", "#c0392b"], title="Lots and rejections per week")
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), legend_title="", xaxis_title="", yaxis_title="")
        st.plotly_chart(fig, use_container_width=True)
        sc = bk.groupby("supplier_name").agg(lots=("doc_id", "size"),
                                             rejected=("decision", lambda x: x.isin(["reject", "conditional"]).mean()),
                                             stp=("straight_through", "mean")).reset_index().sort_values("rejected")
        fig = px.bar(sc, y="supplier_name", x="rejected", orientation="h", height=300, text_auto=".0%",
                     title="Share of lots rejected or under deviation, by supplier", labels={"supplier_name": "", "rejected": ""})
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), xaxis_tickformat=".0%")
        st.plotly_chart(fig, use_container_width=True)
    with right:
        par = ch[ch.nok].groupby("characteristic").size().sort_values(ascending=False).head(10).reset_index(name="NOK lots")
        fig = px.bar(par, x="NOK lots", y="characteristic", orientation="h", height=300, title="Most frequent nonconformities")
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), yaxis=dict(autorange="reversed"), yaxis_title="")
        st.plotly_chart(fig, use_container_width=True)
        ex = pd.Series([e for es in d.exceptions for e in es]).value_counts().reset_index()
        ex.columns = ["exception", "documents"]
        fig = px.bar(ex, x="documents", y="exception", orientation="h", height=380, title="Why documents needed a person")
        fig.update_yaxes(dtick=1)
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), yaxis=dict(autorange="reversed"), yaxis_title="")
        st.plotly_chart(fig, use_container_width=True)


def page_report():
    st.title("Weekly report")
    html = weekly_html(DB, today())
    st.download_button("Download HTML", html, file_name=f"incoming-quality-{today()}.html", mime="text/html")
    st.components.v1.html(html, height=1100, scrolling=True)


def page_audit():
    st.title("Audit log")
    ok, broken = wf().audit.verify()
    (st.success if ok else st.error)(f"Hash chain {'intact' if ok else 'broken at event ' + str(broken)} · "
                                     f"{len(wf().audit.events())} events")
    ev = pd.DataFrame(wf().audit.events())
    who = st.multiselect("Actor", sorted(ev.actor.unique()))
    what = st.multiselect("Action", sorted(ev.action.unique()), default=["corrected", "quality_decision", "qm_approval", "manual_entry"])
    v = ev
    if who:
        v = v[v.actor.isin(who)]
    if what:
        v = v[v.action.isin(what)]
    st.dataframe(v.sort_values("seq", ascending=False), hide_index=True, use_container_width=True, height=600)


# deep links (used in the Teams/e-mail notifications): ?page=Review&doc=IR-0123
_qp = st.query_params
if "doc" in _qp and st.session_state.get("_deeplink") != _qp["doc"]:
    st.session_state["doc"], st.session_state["page"] = _qp["doc"], _qp.get("page", "Review")
    st.session_state["_deeplink"] = _qp["doc"]
elif "page" in _qp and "_deeplink_page" not in st.session_state:
    st.session_state["page"] = st.session_state["_deeplink_page"] = _qp["page"]

PAGES = {"Queues": page_queues, "Review": page_review, "Add a report": page_upload, "Dashboard": page_dashboard,
         "Weekly report": page_report, "Audit log": page_audit}
with st.sidebar:
    st.markdown("### 🔎 Inspection reports")
    page = st.radio("Go to", list(PAGES), index=list(PAGES).index(st.session_state.get("page", "Queues")),
                    label_visibility="collapsed")
    st.session_state["page"] = page
    st.session_state["today"] = st.date_input("Today", value=today())
    st.caption(f"Quality policy v{POL['version']} · demo data: fictional suppliers")
PAGES[page]()
