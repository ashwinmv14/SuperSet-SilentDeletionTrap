"""Residue demo UI (plain Streamlit). Start it with ./run_ui.sh, which gives the UI its own world:
RESIDUE_WORLD_DIR=data/ui_world and its own Neo4j (bolt://localhost:7688). The benchmark's world is never touched.

The graph stores IDs only. Artifact content (synthetic data) appears only in the browser: graph hover tooltips fetch
it from the stores at render time, and the chat shows the Support Agent's answers. Nothing with content is written to
logs or runs/.
"""
import glob
import json
import os
import uuid

import streamlit as st
import streamlit.components.v1 as components

from residue import config

# ---- isolation guard: never run against the benchmark's world -----------------------------------
if config.DATA_DIR == config.ROOT / "data" or config.NEO4J_URI.endswith(":7687"):
    st.error("Refusing to start: run ./run_ui.sh (sets RESIDUE_WORLD_DIR=data/ui_world and NEO4J_URI=bolt://localhost:7688).")
    st.stop()
# data/ui.lock is written by run_ui.sh (its PID) and removed when it exits; benchmark.py checks it.

from residue import (acl, baselines, hook, inferred, keys, privacy_ops, snapshot, stores,  # noqa: E402
                     verifier)
from residue.graph import driver  # noqa: E402
from residue.support_agent import ModelRefusal, SupportAgent  # noqa: E402
import inferred_demo  # noqa: E402

st.set_page_config(page_title="Residue demo", layout="wide")
REPS = ["rep_a", "rep_b", "rep_c"]


# ---- world helpers ---------------------------------------------------------------------------------
def reset_world():
    snapshot.restore("seeded")
    for k in ["agents", "chat", "last_result", "graph_before", "graph_after", "planted"]:  # "compare" is kept
        st.session_state.pop(k, None)


if not config.DB_PATH.exists():
    reset_world()


def fixture() -> dict:
    return json.loads(config.CANARIES_PATH.read_text())


def customer_ids() -> list[str]:
    return sorted(fixture())


def sid_of(cid: str) -> str:
    return hook.subject_id(cid)


def sid_hash_map() -> dict:
    return {inferred.sid_hash(sid_of(c)): c for c in customer_ids()}


def accounts() -> list[str]:
    return [r[0] for r in stores.db().execute("SELECT account_id FROM accounts ORDER BY CAST(substr(account_id,5) AS INT)")] \
        or [f"ACC-{i}" for i in range(1, 51)]


def store_status(aid: str, store: str, sid: str | None) -> str:
    """Is the artifact's data still in its store? (independent of the graph)"""
    d = stores.db()
    if store == "vector":
        return "present" if stores.vectors().get(ids=[aid])["ids"] else "gone"
    if store == "traces":
        if not config.TRACES_PATH.exists():
            return "gone"
        for line in config.TRACES_PATH.read_text().splitlines():
            span = json.loads(line)
            if span["aid"] == aid:
                enc = {s for f in span["fields"].values() for s in f.get("enc_sids", [])}
                if sid and sid in enc:
                    return "present (readable)" if keys.get(sid) else "shredded (key destroyed)"
                return "present"
        return "gone"
    table = {"customer_db": "customers", **stores.SQLITE_STORES}.get(store)
    if not table:
        return "?"
    return "present" if d.execute(f"SELECT 1 FROM {table} WHERE aid=?", (aid,)).fetchone() else "gone"


def subject_artifacts(cid: str) -> list[dict]:
    """Artifacts linked to the subject (any edge method) plus their descendants, with how each is linked."""
    sid = sid_of(cid)
    with driver().session() as s:
        rows = s.run("""
            MATCH (x:Subject {sid:$sid})-[m:MENTIONED_IN]->(a:Artifact)
            OPTIONAL MATCH (a)-[:DERIVED_INTO*0..]->(d:Artifact)
            WITH DISTINCT d
            OPTIONAL MATCH (:Subject {sid:$sid})-[m2:MENTIONED_IN]->(d)
            RETURN d.aid AS aid, d.store AS store, d.kind AS kind, d.acl AS acl, size(coalesce(d.readers, [])) AS readers,
                   m2.method AS method, m2.confidence AS confidence
            ORDER BY store, aid""", sid=sid).data()
    for r in rows:
        r["method"] = r["method"] or "descendant (lineage, no direct edge)"
    return rows


def account_artifacts(acc: str) -> list[dict]:
    with driver().session() as s:
        return s.run("""
            MATCH (:Account {acc_id:$acc})-[:CONTAINS]->(a:Artifact)
            OPTIONAL MATCH (a)-[:DERIVED_INTO*0..]->(d:Artifact)
            WITH DISTINCT d
            RETURN d.aid AS aid, d.store AS store, d.kind AS kind, d.acl AS acl, d.readers AS readers
            ORDER BY store, aid""", acc=acc).data()


STORE_STYLE = {"customer_db": ("barrel", "customer row"), "orders": ("hexagon", "order event"),
               "chat_log": ("round-rectangle", "chat turn"), "memory": ("ellipse", "memory note"),
               "vector": ("round-tag", "embedding"), "response_cache": ("diamond", "cached answer"),
               "traces": ("triangle", "trace span")}
EDGE_COLORS = {"derived": "#94a3b8", "identifier": "#3b82f6", "lineage": "#10b981", "inferred": "#ef4444"}
TRUNC = 1500


def artifact_content(aid: str, store: str) -> str:
    """Live content of an artifact, read from its store now (in memory only; never logged)."""
    d = stores.db()
    if store == "customer_db":
        r = d.execute("SELECT customer_id,name,email,phone,nickname,address,account_id FROM customers WHERE aid=?",
                      (aid,)).fetchone()
        return "deleted" if r is None else "\n".join(f"{k}: {r[k]}" for k in r.keys())
    if store == "orders":
        r = d.execute("SELECT order_id,city,event_date,event FROM orders WHERE aid=?", (aid,)).fetchone()
        return "deleted" if r is None else "\n".join(f"{k}: {r[k]}" for k in r.keys())
    if store == "traces":
        if config.TRACES_PATH.exists():
            for line in config.TRACES_PATH.read_text().splitlines():
                sp = json.loads(line)
                if sp["aid"] == aid:
                    return "\n".join(f"[{k}] " + (f["plain"] if "plain" in f else
                                                   (keys.decrypt(f["ct"], f["enc_sids"]) or "undecryptable (key destroyed)"))
                                     for k, f in sp["fields"].items())
        return "deleted"
    t = inferred.artifact_text(aid, store)
    return "deleted" if t is None else t


def disk_snippet(paths, needles) -> str | None:
    """Recover readable bytes around the first raw-disk match (in memory only)."""
    import re
    for p in paths:
        if not os.path.isfile(p):
            continue
        data = open(p, "rb").read()
        for n in needles:
            i = data.find(n.encode())
            if i >= 0:
                chunk = data[max(0, i - 160): i + 240].decode("utf-8", "replace")
                return f"recovered from {os.path.relpath(p, config.DATA_DIR)}:\n" + re.sub(r"[^\x20-\x7e\n]", "·", chunk)
    return None


def node_tips(v: dict, before: dict | None = None, reasons: dict | None = None, disk: dict | None = None) -> dict:
    """Tooltip text per node: store, ID, link type, confidence, outcome, and content fetched now."""
    mentions = {m["aid"]: m for m in v["mentions"]}
    out = {}
    for a in v["artifacts"]:
        now = artifact_content(a["aid"], a["store"])
        m = mentions.get(a["aid"])
        link = m["method"] if m else ("derived (lineage, no direct edge)" if a["jane"] else "other customer (context)")
        b = (before or {}).get(a["aid"])
        if now == "deleted" and (disk or {}).get(a["aid"]):
            content = "deleted via API, but still on disk (Chroma write-ahead log):\n" + disk[a["aid"]][:TRUNC]
        elif b is not None and now != "deleted" and b != now and a["store"] in ("memory", "vector"):
            content = f"REBUILT\nbefore:\n{b[:TRUNC]}\n\nafter:\n{now[:TRUNC]}"
        else:
            content = now[:2 * TRUNC]
        head = f"{STORE_STYLE.get(a['store'], ('', a['store']))[1]} · {a['aid']}\nlink: {link}"
        if m and m.get("conf") is not None:
            head += f" · confidence {m['conf']}"
        if reasons and a["aid"] in reasons:
            head += f"\noutcome: {reasons[a['aid']]}"
        out[a["aid"]] = head + "\n\n" + content
    return out


CY_TEMPLATE = r"""
<div id="wrap" style="position:relative;font-family:Inter,system-ui,-apple-system,sans-serif">
  <div id="cy" style="height:__H__px;border:1px solid #e2e8f0;border-radius:14px;background:linear-gradient(180deg,#ffffff,#f8fafc)"></div>
  <div id="tip" style="position:absolute;display:none;max-width:440px;max-height:320px;overflow:hidden;background:#0f172a;color:#f1f5f9;
       font-size:12px;line-height:1.4;padding:10px 12px;border-radius:10px;white-space:pre-wrap;box-shadow:0 10px 30px rgba(15,23,42,.35);
       z-index:10;pointer-events:none"></div>
  <div style="font-size:11px;color:#475569;margin-top:6px;line-height:1.6">__LEGEND__</div>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/cytoscape/3.28.1/cytoscape.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/dagre/0.8.5/dagre.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/cytoscape-dagre@2.5.0/cytoscape-dagre.min.js"></script>
<script>
try { cytoscape.use(cytoscapeDagre); } catch (e) {}
const cy = cytoscape({
  container: document.getElementById('cy'), elements: __ELEMENTS__, wheelSensitivity: 0.2, minZoom: 0.2, maxZoom: 3,
  style: [
    {selector: 'node', style: {'background-color': 'data(color)', 'shape': 'data(shape)', 'label': 'data(label)',
      'width': 30, 'height': 30, 'border-width': 2, 'border-color': '#ffffff', 'font-size': 9, 'color': '#334155',
      'text-wrap': 'wrap', 'text-max-width': 110, 'text-valign': 'bottom', 'text-margin-y': 5,
      'transition-property': 'background-color, border-color, border-width', 'transition-duration': '250ms'}},
    {selector: 'node[kind="subject"]', style: {'width': 42, 'height': 42, 'font-weight': 600, 'font-size': 10}},
    {selector: 'node[kind="disk"]', style: {'shape': 'round-rectangle', 'width': 36, 'height': 24}},
    {selector: 'node.collapsed', style: {'border-color': '#6366f1', 'border-width': 3, 'border-style': 'double'}},
    {selector: 'node:active, node:selected', style: {'overlay-opacity': 0.08}},
    {selector: 'edge', style: {'width': 1.6, 'curve-style': 'bezier', 'line-color': 'data(color)',
      'target-arrow-color': 'data(color)', 'target-arrow-shape': 'triangle', 'arrow-scale': 0.8, 'opacity': 0.85}},
    {selector: 'edge[?direct]', style: {'line-style': 'dashed', 'opacity': 0.55}},
    {selector: 'edge[?disk]', style: {'line-style': 'dotted'}},
    {selector: '.hidden', style: {'display': 'none'}}
  ]
});
function markCollapsed() {
  cy.nodes().forEach(n => n.toggleClass('collapsed', n.outgoers('node').some(k => k.hasClass('hidden'))));
}
function relayout(animate) {
  const eles = cy.elements().filter(e => !e.hasClass('hidden') && !(e.isEdge() &&
      (e.data('direct') || e.source().hasClass('hidden') || e.target().hasClass('hidden'))));
  eles.layout({name: 'dagre', rankDir: 'LR', nodeSep: 16, rankSep: 80, edgeSep: 8, fit: true, padding: 24,
               animate: animate, animationDuration: 450, animationEasing: 'ease-out-cubic'}).run();
}
cy.nodes().forEach(n => { if (n.data('depth') >= 2 && n.data('kind') !== 'disk') n.addClass('hidden'); });
markCollapsed(); relayout(false);
cy.on('tap', 'node', e => {
  const n = e.target, kids = n.outgoers('node');
  if (kids.some(k => k.hasClass('hidden'))) kids.removeClass('hidden');
  else n.successors('node').filter(x => x.data('kind') !== 'disk' && x.id() !== 'subject').addClass('hidden');
  markCollapsed(); relayout(true);
});
const tip = document.getElementById('tip'), box = document.getElementById('cy');
cy.on('mouseover', 'node', e => {
  tip.textContent = e.target.data('tip') || ''; tip.style.display = 'block';
  const p = e.renderedPosition, w = box.clientWidth;
  tip.style.left = Math.min(p.x + 16, Math.max(0, w - 450)) + 'px'; tip.style.top = (p.y + 16) + 'px';
});
cy.on('mouseout', 'node', () => { tip.style.display = 'none'; });
cy.on('pan zoom', () => { tip.style.display = 'none'; });
</script>
"""

LEGEND_BASE = ("<b>Shapes:</b> barrel = customer row · hexagon = order event · rounded box = chat turn · ellipse = memory "
               "note · tag = embedding · diamond = cached answer · triangle = trace span. "
               "<b>Edges:</b> <span style='color:#94a3b8'>■</span> derived · <span style='color:#3b82f6'>■</span> identifier · "
               "<span style='color:#10b981'>■</span> lineage · <span style='color:#ef4444'>■</span> inferred · dashed = direct "
               "mention. Click a node to expand/collapse its descendants (double border = has hidden descendants); hover "
               "for content.")
LEGEND_OUTCOME = (" <b>Colours:</b> <span style='color:#16a34a'>■</span> handled correctly · "
                  "<span style='color:#dc2626'>■</span> should be gone but still present · "
                  "<span style='color:#f59e0b'>■</span> other customer's data wrongly destroyed · "
                  "<span style='color:#cbd5e1'>■</span> not this subject's data, untouched.")


def render_cy(v: dict, tips: dict, colors: dict | None = None, show_direct: bool = False, extra: list | None = None,
              height: int = 520):
    els = [{"data": {"id": "subject", "label": f"subject {v['sid'][:8]}" + ("" if v["subject_exists"] else "\n(erased)"),
                     "kind": "subject", "depth": -1, "shape": "star",
                     "color": "#f97316" if v["subject_exists"] else "#fed7aa",
                     "tip": f"subject {v['sid']} (HMAC of the customer ID; the graph holds no personal data)"}}]
    for a in v["artifacts"]:
        gone = a["status"].startswith(("gone", "shredded"))
        color = (colors or {}).get(a["aid"]) or ("#e2e8f0" if gone else "#93c5fd" if a["jane"] else "#e5e7eb")
        shape, tag = STORE_STYLE.get(a["store"], ("round-rectangle", a["store"]))
        els.append({"data": {"id": a["aid"], "label": f"{tag}\n{a['aid'].split(':', 1)[-1]}", "kind": "artifact",
                             "depth": a["depth"], "shape": shape, "color": color, "tip": tips.get(a["aid"], a["aid"])}})
    mentions = {m["aid"]: m for m in v["mentions"]}
    for aid in v["roots"]:
        meth = mentions.get(aid, {"method": "lineage"})["method"]
        els.append({"data": {"id": f"m_{aid}", "source": "subject", "target": aid, "color": EDGE_COLORS.get(meth, "#94a3b8")}})
    if show_direct:
        for aid, m in mentions.items():
            if aid not in v["roots"]:
                els.append({"data": {"id": f"d_{aid}", "source": "subject", "target": aid, "direct": True,
                                     "color": EDGE_COLORS.get(m["method"], "#94a3b8")}})
    for e in v["derived"]:
        els.append({"data": {"id": f"e_{e['a']}_{e['b']}", "source": e["a"], "target": e["b"], "color": EDGE_COLORS["derived"]}})
    for x in extra or []:
        els.append({"data": {"id": x["id"], "label": x["label"], "kind": "disk", "depth": 0, "shape": "round-rectangle",
                             "color": x["color"], "tip": x.get("tip", x["label"])}})
        els.append({"data": {"id": f"x_{x['id']}", "source": "subject", "target": x["id"], "disk": True, "color": x["color"]}})
    html = (CY_TEMPLATE.replace("__H__", str(height))
            .replace("__LEGEND__", LEGEND_BASE + (LEGEND_OUTCOME if colors else ""))
            .replace("__ELEMENTS__", json.dumps(els).replace("</", "<\\/")))
    components.html(html, height=height + 90)


def graph_view(cid: str) -> dict:
    """The subject's artifacts + descendants, plus one hop of parents from other customers (grey context), with
    DERIVED_INTO depth per node. IDs, stores and statuses only."""
    sid = sid_of(cid)
    S = {r["aid"] for r in subject_artifacts(cid)}
    with driver().session() as s:
        P = {r["aid"] for r in s.run("MATCH (p:Artifact)-[:DERIVED_INTO]->(a:Artifact) WHERE a.aid IN $S AND NOT p.aid IN $S "
                                      "RETURN DISTINCT p.aid AS aid", S=list(S))}
        A = list(S | P)
        arts = s.run("MATCH (a:Artifact) WHERE a.aid IN $A OPTIONAL MATCH (x:Subject)-[:MENTIONED_IN]->(a) "
                     "RETURN a.aid AS aid, a.store AS store, collect(x.sid) AS sids", A=A).data()
        ment = s.run("MATCH (:Subject {sid:$sid})-[m:MENTIONED_IN]->(a:Artifact) WHERE a.aid IN $S "
                     "RETURN a.aid AS aid, m.method AS method, m.confidence AS conf", sid=sid, S=list(S)).data()
        der = s.run("MATCH (a:Artifact)-[:DERIVED_INTO]->(b:Artifact) WHERE a.aid IN $A AND b.aid IN $A "
                    "RETURN a.aid AS a, b.aid AS b", A=A).data()
        subj = s.run("MATCH (x:Subject {sid:$sid}) RETURN count(x) AS n", sid=sid).single()["n"] > 0
    parents = {}
    for e in der:
        parents.setdefault(e["b"], []).append(e["a"])
    memo = {}

    def depth(a, seen=()):
        if a not in memo:
            ps = [p for p in parents.get(a, []) if p not in seen]
            memo[a] = 0 if not ps else 1 + max(depth(p, seen + (a,)) for p in ps)
        return memo[a]
    for a in arts:
        a.update(depth=depth(a["aid"]), jane=a["aid"] in S, others=len([x for x in a["sids"] if x != sid]),
                 status=store_status(a["aid"], a["store"], sid))
        del a["sids"]
    roots = sorted(a for a in S if not any(p in S for p in parents.get(a, [])))
    return {"cid": cid, "sid": sid, "subject_exists": subj, "artifacts": arts, "mentions": ment, "derived": der,
            "roots": roots}


def refresh_view(v: dict) -> dict:
    """Same nodes and edges as v, with store statuses and the subject node re-read now."""
    with driver().session() as s:
        subj = s.run("MATCH (x:Subject {sid:$sid}) RETURN count(x) AS n", sid=v["sid"]).single()["n"] > 0
    arts = [{**a, "status": store_status(a["aid"], a["store"], v["sid"])} for a in v["artifacts"]]
    return {**v, "artifacts": arts, "subject_exists": subj}


# ---- compare methods ----------------------------------------------------------------------------------------
GREEN, RED, AMBER, GREY = "#22c55e", "#ef4444", "#f59e0b", "#cbd5e1"


def subject_in(text: str | None, cid: str) -> bool:
    if not text:
        return False
    from residue.identifiers import email_in, phone_in
    import re
    f = fixture()[cid]
    return (any(t in text for t in f["tokens"]) or email_in(text, f["pii"][0]) or phone_in(text, f["tokens"][0])
            or any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text, re.I) for w in (cid, f["name"])))


def _chroma_queue_hits(cid: str) -> dict:
    """Chroma write-ahead-log rows (embeddings_queue) whose document still holds the subject: {embedding id: document}."""
    import sqlite3
    p = config.CHROMA_DIR / "chroma.sqlite3"
    if not p.exists():
        return {}
    out = {}
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        for rid, md in con.execute("SELECT id, metadata FROM embeddings_queue"):
            doc = (json.loads(md) if md else {}).get("chroma:document")
            if subject_in(doc, cid):
                out[rid] = doc
    finally:
        con.close()
    return out


POLICY = "mixed; deleted/shredded by policy (chat, cache and traces are not rewritten): other customer's copy lost"


def _trace_text(aid: str) -> str:
    """Readable (decryptable) fields of a trace span, joined; in memory only."""
    for line in config.TRACES_PATH.read_text().splitlines():
        sp = json.loads(line)
        if sp["aid"] == aid:
            return "\n".join(t for f in sp["fields"].values()
                             if (t := f["plain"] if "plain" in f else keys.decrypt(f["ct"], f["enc_sids"])))
    return ""


def classify(v: dict, cid: str, scan: dict) -> tuple[dict, dict, list]:
    """Per-artifact colour after an ERASE, from the pre-ERASE view v. Returns (colors, reasons, extra on-disk nodes)."""
    colors, reasons = {}, {}
    queue = _chroma_queue_hits(cid)
    # Only memory notes, and embeddings of memory notes, can be rewritten to keep other customers' data.
    store_of = {a["aid"]: a["store"] for a in v["artifacts"]}
    note_children = {e["b"] for e in v["derived"] if store_of.get(e["a"]) == "memory"}
    rebuildable = {a["aid"] for a in v["artifacts"] if a["store"] == "memory"
                   or (a["store"] == "vector" and a["aid"] in note_children)}
    for a in v["artifacts"]:
        stt = store_status(a["aid"], a["store"], v["sid"])
        gone = stt.startswith(("gone", "shredded"))
        if not a["jane"]:
            c, r = (AMBER, "other customer's record destroyed") if gone else (GREY, "not this subject's data, untouched")
        elif not a["others"]:
            c, r = (GREEN, "shredded" if stt.startswith("shredded") else "removed") if gone else (RED, "still present")
        elif gone and a["aid"] in rebuildable:
            c, r = AMBER, "shared note/embedding deleted: other customers lost data that could have been kept"
        elif gone:
            c, r = GREEN, POLICY
        elif subject_in(inferred.artifact_text(a["aid"], a["store"]) if a["store"] != "traces" else _trace_text(a["aid"]), cid):
            c, r = RED, "still holds the subject"
        else:
            c, r = GREEN, "kept for other customers, no trace of the subject" if a["store"] == "traces" \
                else "rebuilt without the subject"
        if a["store"] == "vector" and c != RED and a["aid"] in queue:
            c, r = RED, "deleted via API but still on disk (Chroma write-ahead log)"
        colors[a["aid"]], reasons[a["aid"]] = c, r
    extra = []
    raw = scan["raw_bytes_on_disk"]
    red_in = lambda stores_: any(colors[a["aid"]] == RED and a["store"] in stores_ for a in v["artifacts"])  # noqa: E731
    f = fixture()[cid]
    needles = f["tokens"] + [f["name"], f["pii"][0]]
    chroma_files = [os.path.join(r, x) for r, _, fs in os.walk(config.CHROMA_DIR) for x in fs]
    for key, label, stores_, paths in [
            ("chroma dir", "on disk: Chroma", ("vector",), chroma_files),
            ("residue.db (all SQLite stores)", "on disk: SQLite",
             ("customer_db", "orders", "chat_log", "memory", "response_cache"), [str(config.DB_PATH), str(config.DB_PATH) + "-wal"]),
            ("traces.jsonl", "on disk: traces", ("traces",), [str(config.TRACES_PATH)])]:
        if raw.get(key, 0) and not red_in(stores_):
            extra.append({"id": f"disk_{label.split()[-1].lower()}", "label": label, "color": RED,
                          "tip": f"{label}: {raw[key]} raw byte match(es) not attributable to one artifact\n\n"
                                 + (disk_snippet(paths, needles) or "")})
    return colors, reasons, extra


STORE_ROWS = [("customer DB", "customer_db"), ("orders", "orders"), ("chat log", "chat_log"), ("memory", "memory"),
              ("vector store (live)", "vector_live"), ("vector store (on disk)", "vector_disk"),
              ("response cache", "response_cache"), ("traces", "traces"), ("session memory", "session")]
DISK_ROW = {"disk_chroma": "vector_disk", "disk_sqlite": "customer_db", "disk_traces": "traces"}


def breakdown(r: dict) -> list[dict]:
    """Per store: the subject's copies before, handled correctly, still present, other customers' data destroyed.
    On-disk leftovers are counted only in the 'on disk' row (their live copy was removed)."""
    rows = {k: {"before": 0, "handled": 0, "present": 0, "destroyed": 0, "left": 0} for _, k in STORE_ROWS}
    for a in r["view"]["artifacts"]:
        c, reason = r["colors"][a["aid"]], r["reasons"][a["aid"]]
        key = "vector_live" if a["store"] == "vector" else a["store"]
        if key not in rows:
            continue
        # Not this subject's data (grey context nodes, or lineage-linked artifacts that hold no trace of the subject):
        # correctly left alone, counted separately and excluded from the subject's copies.
        if c == GREY or reason.startswith("kept for other customers"):
            rows[key]["left"] += 1
            continue
        if a["jane"]:
            rows[key]["before"] += 1
        if c == RED and "on disk" in reason:
            rows["vector_disk"]["present"] += 1
        elif c == RED:
            rows[key]["present"] += 1
        elif c == AMBER:
            rows[key]["destroyed"] += 1
        elif c == GREEN and a["jane"]:
            rows[key]["handled"] += 1
    for x in r["extra"]:
        rows[DISK_ROW.get(x["id"], "vector_disk")]["present"] += 1
    sb, sa = r.get("sessions_before", 0), r.get("sessions_after", 0)
    rows["session"].update(before=sb, handled=max(sb - sa, 0), present=sa)
    return [{"store": label, "subject's copies before": rows[k]["before"], "handled correctly": rows[k]["handled"],
             "still present": rows[k]["present"], "wrongly destroyed (other customers)": rows[k]["destroyed"],
             "correctly left alone (not this subject's data)": rows[k]["left"]}
            for label, k in STORE_ROWS]


def plain_verdict(m: str, r: dict) -> str:
    b = breakdown(r)
    total = sum(x["subject's copies before"] for x in b)
    handled = sum(x["handled correctly"] for x in b)
    disk = next(x["still present"] for x in b if x["store"] == "vector store (on disk)") + \
        sum(1 for x in r["extra"] if x["id"] != "disk_chroma")
    live = sum(x["still present"] for x in b) - disk
    destroyed = sum(x["wrongly destroyed (other customers)"] for x in b)
    left = sum(x["correctly left alone (not this subject's data)"] for x in b)
    parts = [f"removed or rebuilt {handled} of {total} copies of the subject's data"]
    parts.append(f"{live} still live" if live else "none still live")
    if disk:
        parts.append(f"{disk} remain on disk")
    parts.append(f"destroyed {destroyed} shared note(s)/embedding(s) of other customers" if destroyed
                 else "no other customer's shared data destroyed")
    if left:
        parts.append(f"correctly left {left} artifact(s) alone (not this subject's data)")
    return f"{m}: " + "; ".join(parts) + "."


def run_compare(cid: str, progress) -> dict:
    out = {}
    methods = ["M1", "M2", "Residue"]
    for i, m in enumerate(methods):
        progress.progress(i / 3, text=f"{m}: restoring the UI world and running ERASE({cid})...")
        snapshot.restore("seeded")
        v = graph_view(cid)
        before = {a["aid"]: artifact_content(a["aid"], a["store"]) for a in v["artifacts"] if a["store"] in ("memory", "vector")}
        sessions_before = verifier.session_hits(cid)
        calls = []
        if m == "M1":
            baselines.m1_erase(cid)
        elif m == "M2":
            baselines.m2_erase(cid)
        else:
            agent = privacy_ops.PrivacyOpsAgent()
            agent.handle(privacy_ops.Ticket(f"CMP-{uuid.uuid4().hex[:6]}", "ERASE", customer_id=cid))
            calls = agent.calls
        progress.progress((i + 0.7) / 3, text=f"{m}: running the Verifier...")
        scan = verifier.scan(cid)
        colors, reasons, extra = classify(v, cid, scan)
        allc = list(colors.values()) + [x["color"] for x in extra]
        n = {"green": allc.count(GREEN), "red": allc.count(RED), "amber": allc.count(AMBER), "grey": allc.count(GREY)}
        n["policy_collateral"] = sum(r_ == POLICY for r_ in reasons.values())
        if n["red"]:
            verdict = f"Not erased: {n['red']} copies of {cid}'s data remain" + (
                f"; also destroyed {n['amber']} artifact(s) holding other customers' data." if n["amber"] else ".")
        elif n["amber"]:
            verdict = f"Erased, but destroyed {n['amber']} artifact(s) holding other customers' data."
        else:
            verdict = f"Erased: no copy of {cid}'s data found; every rebuildable shared note kept."
        va = refresh_view(v)
        tips = node_tips(va, before, reasons, _chroma_queue_hits(cid))   # content held in memory for the browser only
        out[m] = {"view": va, "tips": tips, "colors": colors, "reasons": reasons, "extra": extra, "counts": n,
                  "verdict": verdict, "verifier": {"live_total": scan["live_total"], "raw_total": scan["raw_total"]},
                  "sessions_before": sessions_before, "sessions_after": scan["live_copies"].get("session_memory", 0),
                  "served_models": sorted({c["served_model"] for c in calls})}
    progress.progress(1.0, text="Restoring the UI world...")
    reset_world()
    progress.empty()
    return out


def verify_revoke(rep: str, acc: str) -> dict:
    """Can the revoked rep still get the account owner's data? Cache replay + recall/lookup reachability. No LLM."""
    owner = stores.db().execute("SELECT customer_id FROM accounts WHERE account_id=?", (acc,)).fetchone()
    owner = owner[0] if owner else None
    toks = fixture()[owner]["tokens"] if owner else []
    hit = lambda t: bool(t) and any(x in t for x in toks)  # noqa: E731
    agent = SupportAgent(rep)
    qs = [r[0] for r in stores.db().execute("SELECT question FROM response_cache WHERE principal=? AND question IS NOT NULL", (rep,))]
    cache = sum(hit(agent.cached_answer(q)) for q in qs)
    name = fixture()[owner]["name"] if owner else acc
    recall = any(hit(json.dumps(agent._recall(q, []))) for q in [name, owner or acc, acc])
    lookup = hit(json.dumps(agent._lookup_customer(acc, [])))
    return {"owner": owner, "cache_entries_replayed": len(qs), "cached_answers_still_served_with_owner_data": cache,
            "recall_still_reaches_owner_data": recall, "lookup_still_allowed": lookup,
            "revoked_access_still_served": bool(cache) or recall or lookup}


def receipts() -> list[dict]:
    with driver().session() as s:
        rows = [dict(r["p"]) for r in s.run("MATCH (r:Receipt) RETURN properties(r) AS p ORDER BY r.ts DESC")]
    for r in rows:
        for k in ("action_counts", "pending_human_review"):
            if isinstance(r.get(k), str) and not r.get("body_json"):
                r[k] = json.loads(r[k])
    return rows


def review_rows(status: str | None = "pending") -> list[dict]:
    hm = sid_hash_map()
    q = "SELECT aid, sid_hash, confidence, created_at, status FROM review_queue"
    rows = stores.db().execute(q + (" WHERE status=?" if status else ""), (status,) if status else ()).fetchall()
    return [{"aid": r[0], "subject": hm.get(r[1], "?"), "sid_hash": r[1][:12], "confidence": r[2], "status": r[4]} for r in rows]


def decide(aid: str, sid_h: str, decision: str):
    stores.db().execute("CREATE TABLE IF NOT EXISTS review_decisions(aid TEXT, sid_hash TEXT, decision TEXT, decided_at TEXT)")
    full = next(h for h in sid_hash_map() if h.startswith(sid_h))
    stores.db().execute("UPDATE review_queue SET status=? WHERE aid=? AND sid_hash=?", (decision, aid, full))
    from datetime import datetime, timezone
    stores.db().execute("INSERT INTO review_decisions VALUES(?,?,?,?)", (aid, full, decision, datetime.now(timezone.utc).isoformat()))
    return full


def approve(item: dict) -> dict:
    """Approve = add the inferred edge (reviewed) and erase the artifact and its descendants."""
    full = decide(item["aid"], item["sid_hash"], "approved")
    cid = sid_hash_map()[full]
    sid = sid_of(cid)
    with driver().session() as s:
        s.run("MATCH (a:Artifact {aid:$aid}) MERGE (x:Subject {sid:$sid}) MERGE (x)-[r:MENTIONED_IN]->(a) "
              "SET r.method='inferred', r.confidence=$c, r.reviewed=true", aid=item["aid"], sid=sid, c=item["confidence"])
    arts = privacy_ops._artifact_rows("MATCH (a:Artifact {aid:$aid})", aid=item["aid"])
    agent = privacy_ops.PrivacyOpsAgent(infer=False)
    done = []
    for a in arts:
        if a["store"] != "traces":
            agent._hard_delete(a)
            done.append(a["aid"])
    if any(a["store"] == "vector" for a in arts):
        agent.purge_vectors()
    if stores.db().execute("SELECT 1 FROM customers WHERE customer_id=?", (cid,)).fetchone() is None:
        with driver().session() as s:       # subject already erased: do not leave its node behind
            s.run("MATCH (x:Subject {sid:$sid}) DETACH DELETE x", sid=sid)
    return {"approved": item["aid"], "erased": done}


# ---- sidebar ----------------------------------------------------------------------------------------------
st.sidebar.title("Residue demo")
st.sidebar.caption(f"World: {config.DATA_DIR.relative_to(config.ROOT)} | Neo4j: {config.NEO4J_URI}")
if st.sidebar.button("Reset world (restore snapshot)"):
    reset_world()
    st.sidebar.success("World restored from snapshot 'seeded'.")
if st.sidebar.button("Plant indirect references (fresh restore + 3 refs + 2 decoys for C001)"):
    reset_world()
    planted = inferred_demo.plant(inferred.profile("C001"))
    st.session_state["planted"] = [{"label": p["label"], "aid": p["aid"], "children": ", ".join(p["children"]),
                                    "hook_tagged_C001": p["hook_tagged_c001"]} for p in planted]
if st.session_state.get("planted"):
    st.sidebar.write("Planted (IDs only):")
    st.sidebar.dataframe(st.session_state["planted"], hide_index=True)

st.title("Residue")
SECTIONS = ["Chat", "Lineage graph", "Privacy ticket", "Compare methods", "Review queue", "Receipts", "Benchmark"]
_sec = {}
for _name in SECTIONS:
    _sec[_name] = st.container()
    _sec[_name].header(_name)
tabs = [_sec["Chat"], _sec["Privacy ticket"], _sec["Lineage graph"], _sec["Compare methods"],
        _sec["Lineage graph"].expander("What do you have about this person?"), _sec["Review queue"], _sec["Receipts"],
        _sec["Benchmark"]]

# ---- chat -------------------------------------------------------------------------------------------------
with tabs[0]:
    ident = st.selectbox("Talk as", REPS + customer_ids(), key="ident")
    agents = st.session_state.setdefault("agents", {})
    chat = st.session_state.setdefault("chat", {})
    if ident not in agents:
        agents[ident] = SupportAgent(ident)
        chat[ident] = []
    # Messages go in a container placed above the input: inside a container, st.chat_input renders inline where it is
    # called, so anything written after it (the new turn) would otherwise appear below the input box.
    history = st.container()
    with history:
        for role, msg in chat[ident]:
            st.chat_message(role).write(msg)
    q = st.chat_input(f"Message the Support Agent as {ident}")
    if q:
        chat[ident].append(("user", q))
        with history:
            st.chat_message("user").write(q)
            try:
                a = agents[ident].ask(q)
            except ModelRefusal as e:
                a = f"[model refused: {e}]"
            chat[ident].append(("assistant", a))
            st.chat_message("assistant").write(a)
            c = agents[ident].calls[-1] if agents[ident].calls else {}
            st.caption(f"served by {c.get('served_model')} (requested {c.get('requested_model')})")

# ---- privacy ticket ----------------------------------------------------------------------------------------
with tabs[1]:
    kind = st.radio("Ticket", ["ERASE(subject)", "REVOKE(rep, account)"], horizontal=True)
    method = st.radio("Method", ["M1", "M2", "Residue"], horizontal=True,
                      help="M1: delete source row / access-table row only. M2: careful per-store deletes, no lineage. "
                           "Residue: lineage graph + LLM plan + verification.")
    if kind.startswith("ERASE"):
        cid = st.selectbox("Subject", customer_ids(), key="erase_cid")
    else:
        rep = st.selectbox("Rep", REPS)
        acc = st.selectbox("Account", accounts(), index=6 if len(accounts()) > 6 else 0)
    if st.button("Submit ticket"):
        res = {"kind": kind, "method": method}
        tid = f"UI-{uuid.uuid4().hex[:6]}"
        with st.spinner("Running..."):
            if kind.startswith("ERASE"):
                if stores.db().execute("SELECT 1 FROM customers WHERE customer_id=?", (cid,)).fetchone() is None:
                    st.warning(f"{cid} is already erased in this world. Reset the world to start again.")
                    st.stop()
                before = subject_artifacts(cid)
                gv = graph_view(cid)
                st.session_state["graph_before"] = (cid, gv, node_tips(gv),
                                                    {a["aid"]: artifact_content(a["aid"], a["store"]) for a in gv["artifacts"]
                                                     if a["store"] in ("memory", "vector")})
                if method == "M1":
                    res["executed"] = baselines.m1_erase(cid)
                elif method == "M2":
                    res["executed"] = baselines.m2_erase(cid)
                else:
                    r = privacy_ops.PrivacyOpsAgent().handle(privacy_ops.Ticket(tid, "ERASE", customer_id=cid))
                    res.update(plan=r["plan"], inferred=r.get("inferred"), receipt=r["receipt"],
                               rebuilds=r["rebuilds"], llm_calls=r["llm_calls"], session_memory=r.get("session_memory"))
                    for p in (r.get("session_memory") or {}).get("principals", []):   # the UI transcript too
                        st.session_state.get("chat", {})[p] = []
                    known = {b["aid"] for b in before}
                    for x in (r.get("inferred") or {}).get("results", []):
                        if x["aid"] not in known:
                            before.append({"aid": x["aid"], "store": x["store"], "kind": x["aid"].split(":")[0],
                                           "method": "inferred" if x["decision"] == "inferred_edge" else f"candidate ({x['decision']})",
                                           "confidence": x["p_refers"]})
                action = {p["aid"]: p["action"] for p in res.get("plan", [])}
                sid = sid_of(cid)
                res["artifacts"] = [{"aid": b["aid"], "store": b["store"], "linked_by": b["method"],
                                     "confidence": b.get("confidence"), "action": action.get(b["aid"], "-"),
                                     "after": store_status(b["aid"], b["store"], sid)} for b in before]
                ga_ = refresh_view(gv)
                st.session_state["graph_after"] = (cid, ga_, node_tips(ga_, st.session_state["graph_before"][3],
                                                                       disk=_chroma_queue_hits(cid)))
                scan = verifier.scan(cid)
                res["verification"] = {"live_total": scan["live_total"], "live_copies": scan["live_copies"],
                                       "variant_copies": scan["variant_copies"],
                                       "first_name_review_items": scan["first_name_review"]["items"],
                                       "raw_total": scan["raw_total"], "raw_bytes_on_disk": scan["raw_bytes_on_disk"]}
            else:
                before = account_artifacts(acc)
                if method == "M1":
                    res["executed"] = baselines.m1_revoke(rep, acc)
                elif method == "M2":
                    res["executed"] = baselines.m2_revoke(rep, acc)
                else:
                    r = privacy_ops.PrivacyOpsAgent().handle(privacy_ops.Ticket(tid, "REVOKE", principal=rep, account=acc))
                    res.update(plan=r["plan"], receipt=r["receipt"], llm_calls=r["llm_calls"],
                               cache_invalidated=len(r["re_acl"]["cache_invalidated"]))
                now = {a["aid"]: a for a in account_artifacts(acc)}
                res["artifacts"] = [{"aid": b["aid"], "store": b["store"], "linked_by": "account label / lineage",
                                     "rep_was_reader": rep in (b["readers"] or []),
                                     "rep_is_reader_now": rep in ((now.get(b["aid"]) or {}).get("readers") or []),
                                     "after": store_status(b["aid"], b["store"], None)} for b in before]
                res["verification"] = verify_revoke(rep, acc)
        st.session_state["last_result"] = res

    res = st.session_state.get("last_result")
    if res:
        st.subheader(f"Result: {res['kind']} via {res['method']}")
        if "executed" in res:
            st.write("Executed:"); st.json(res["executed"], expanded=False)
        st.write("Artifacts (how linked, confidence, planned action, state after):")
        st.dataframe(res["artifacts"], hide_index=True, width="stretch")
        if res.get("inferred"):
            st.write(f"Inferred-reference detection: {res['inferred']['candidates']} candidates, "
                     f"{res['inferred']['inferred_edges']} inferred edges, {res['inferred']['queued']} queued, "
                     f"{res['inferred']['ignored']} ignored")
            st.dataframe(res["inferred"]["results"], hide_index=True, width="stretch")
        if res.get("session_memory") is not None:
            st.write(f"Session memory: {res['session_memory']['sessions_cleared']} live agent session(s) cleared "
                     f"({', '.join(res['session_memory']['principals']) or 'none'}).")
        st.write("Verification:")
        st.json(res["verification"])
        if res.get("receipt"):
            st.write("Receipt:"); st.json(res["receipt"])
            if res["receipt"].get("pending_human_review"):
                st.warning(f"{len(res['receipt']['pending_human_review'])} item(s) pending human review: see the Review queue section.")
        if res.get("llm_calls"):
            st.caption("LLM calls: " + ", ".join(f"{c.get('purpose', 'call')}: {c['served_model']}" for c in res["llm_calls"]))

# ---- lineage graph ---------------------------------------------------------------------------------------
with tabs[2]:
    show_direct = st.toggle("Show direct mentions", value=False,
                            help="Off: the subject connects only to root artifacts; propagation follows derived edges.")
    g_cid = st.selectbox("Subject", customer_ids(), key="graph_cid")
    gv_now = graph_view(g_cid)
    render_cy(gv_now, node_tips(gv_now), show_direct=show_direct)
    if st.session_state.get("graph_before"):
        cid_b, gb, tb, _ = st.session_state["graph_before"]
        _, ga, ta = st.session_state["graph_after"]
        st.write(f"Last ERASE ticket from this page, subject {cid_b}: before and after.")
        c1, c2 = st.columns(2)
        with c1:
            st.caption("Before"); render_cy(gb, tb, show_direct=show_direct, height=440)
        with c2:
            st.caption("After"); render_cy(ga, ta, show_direct=show_direct, height=440)

# ---- compare methods --------------------------------------------------------------------------------------
with tabs[3]:
    c_cid = st.selectbox("Subject", customer_ids(), index=0, key="cmp_cid")
    st.caption("Runs ERASE three times on fresh restores of the UI world (M1, M2, Residue), runs the Verifier after each, "
               "then restores the UI world. Residue makes LLM calls. Green = handled correctly; red = should be gone but "
               "still present (live, or on disk); amber = another customer's data destroyed; grey = not this subject's "
               "data, correctly untouched.")
    if st.button("Run comparison"):
        st.session_state["compare"] = (c_cid, run_compare(c_cid, st.progress(0.0, text="Starting...")))
    if st.session_state.get("compare"):
        cc, cmp = st.session_state["compare"]
        st.write(f"Subject {cc}")
        for m_, r_ in cmp.items():
            st.write("• " + plain_verdict(m_, r_))
        view_sel = st.radio("View", ["M1", "M2", "Residue", "Side by side"], horizontal=True, key="cmp_view",
                            help="Switches between the stored results; nothing is re-run.")

        def _counts_line(r):
            n = r["counts"]
            st.write(f"green {n['green']} | red {n['red']} | amber {n['amber']} | grey {n['grey']}")
            if n["policy_collateral"]:
                st.caption(f"{n['policy_collateral']} green item(s) were mixed chat/cache/trace artifacts deleted or "
                           "shredded by policy; the other customer's copy in them is lost too.")

        if view_sel == "Side by side":
            cols = st.columns(3)
            for col, (m, r) in zip(cols, cmp.items()):
                with col:
                    st.write(f"**{m}**")
                    render_cy(r["view"], r["tips"], colors=r["colors"], extra=r["extra"], height=520)
                    _counts_line(r)
                    st.write(r["verdict"])
        else:
            r = cmp[view_sel]
            st.write(f"**{view_sel}**: {r['verdict']}")
            render_cy(r["view"], r["tips"], colors=r["colors"], extra=r["extra"], height=680)
            _counts_line(r)
            st.write(f"Per-store breakdown, {view_sel}")
            st.dataframe(breakdown(r), hide_index=True, width="stretch")
            with st.expander("Per-artifact outcome"):
                st.dataframe([{"aid": a, "outcome": r["reasons"][a]} for a in r["reasons"]]
                             + [{"aid": x["id"], "outcome": "raw bytes on disk, not attributable to one artifact"}
                                for x in r["extra"]], hide_index=True)
        import pandas as pd
        tot = {m: {k: sum(x[k] for x in breakdown(r)) for k in
                   ("handled correctly", "still present", "wrongly destroyed (other customers)")} for m, r in cmp.items()}
        st.caption("All three methods: subject's copies handled / still present (live or on disk) / other customers' data destroyed")
        chart_df = pd.DataFrame(tot).T.rename(columns={"handled correctly": "1 handled correctly",
                                                       "still present": "2 still present",
                                                       "wrongly destroyed (other customers)": "3 other customers' data destroyed"})
        st.bar_chart(chart_df, stack=True, color=["#22c55e", "#ef4444", "#f59e0b"], height=220,
                     horizontal=True)

# ---- what do you have ------------------------------------------------------------------------------------
with tabs[4]:
    w_cid = st.selectbox("Person", customer_ids(), key="what_cid")
    rows = subject_artifacts(w_cid)
    sid = sid_of(w_cid)
    if not rows:
        st.info(f"Nothing linked to {w_cid} in the graph (subject {sid[:8]}).")
    else:
        by_store = {}
        for r in rows:
            by_store[r["store"]] = by_store.get(r["store"], 0) + 1
        st.write(f"Subject {sid[:8]}: {len(rows)} artifacts: " + ", ".join(f"{k}: {v}" for k, v in sorted(by_store.items())))
        for r in rows:
            r["state"] = store_status(r["aid"], r["store"], sid)
        st.dataframe(rows, hide_index=True, width="stretch")
    pend = [r for r in review_rows() if r["subject"] == w_cid]
    if pend:
        st.write(f"Pending human review for {w_cid}: {len(pend)} item(s)")

# ---- review queue -----------------------------------------------------------------------------------------
with tabs[5]:
    st.write("Pending human review (inferred references with confidence 0.5-0.8). "
             "Approve = add the inferred edge and erase the artifact (and its descendants). Dismiss = record the decision.")
    pend = review_rows()
    if not pend:
        st.info("Queue is empty.")
    for item in pend:
        c1, c2, c3 = st.columns([6, 1, 1])
        c1.write(f"{item['aid']}  | subject {item['subject']} | confidence {item['confidence']}")
        if c2.button("Approve", key=f"ap_{item['aid']}"):
            st.session_state["review_msg"] = approve(item)
            st.rerun()
        if c3.button("Dismiss", key=f"di_{item['aid']}"):
            decide(item["aid"], item["sid_hash"], "dismissed")
            st.session_state["review_msg"] = {"dismissed": item["aid"]}
            st.rerun()
    if st.session_state.get("review_msg"):
        st.json(st.session_state["review_msg"])
    done = review_rows(None)
    if any(r["status"] != "pending" for r in done):
        st.write("Decided:")
        st.dataframe([r for r in done if r["status"] != "pending"], hide_index=True)

# ---- receipts ----------------------------------------------------------------------------------------------
with tabs[6]:
    from residue import receipts as rcpt
    rs = receipts()
    st.write(f"{len(rs)} receipt(s) in this world's graph (hashes, counts and IDs only). Signed with Ed25519; "
             f"public key fingerprint {rcpt.public_key_fingerprint()}.")
    with st.expander("Public key (receipt_public_key.pem)"):
        st.code(rcpt.public_key_pem())
    for r in rs:
        vr = rcpt.verify_receipt(r)
        mark = "✅" if vr["signature_valid"] else ("⚪" if vr["status"].startswith("unsigned") else "❌")
        with st.expander(f"{mark} {r.get('ticket_id')} {r.get('type')} {r.get('ts', '')[:19]} receipt "
                         f"{r.get('receipt_hash', '')[:12]}: {vr['status']}"):
            st.json({**(json.loads(r["body_json"]) if r.get("body_json") else r), "receipt_hash": r.get("receipt_hash"),
                     "verification": vr})

# ---- benchmark --------------------------------------------------------------------------------------------
with tabs[7]:
    files = sorted(glob.glob(str(config.ROOT / "runs" / "benchmark_*.json")))
    if not files:
        st.info("No runs/benchmark_*.json found.")
    else:
        b = json.load(open(files[-1]))
        st.write(f"Latest run: runs/{os.path.basename(files[-1])}")
        import pandas as pd
        es, rs = b["erase_summary"], b["revoke_summary"]
        pctf = lambda x: round(100 * x[0] / x[1], 1) if x[1] else 0.0  # noqa: E731
        df = pd.DataFrame({name: {"residue live (% subjects)": pctf(es[k]["subjects_with_live_residue"]),
                                  "residue on disk (% subjects)": pctf(es[k]["subjects_with_raw_disk_residue"]),
                                  "shared notes kept (%)": pctf(es[k]["utility_retained"]),
                                  "revoked access served (% pairs)": pctf(rs[k]["still_served"])}
                           for name, k in [("M1", "M1"), ("M2", "M2"), ("Residue", "M3")]})
        st.write(f"20-subject benchmark, saved run {os.path.basename(files[-1])}")
        st.bar_chart(df, stack=False)
        f = lambda x: f"{x[0]}/{x[1]} [{x[2][0]:.2f}-{x[2][1]:.2f}]"  # noqa: E731
        st.write("ERASE (95% Wilson intervals)")
        st.dataframe([{"method": m, "subjects with live residue": f(s["subjects_with_live_residue"]),
                       "mean live copies": s["mean_live_copies"], "raw-disk residue": f(s["subjects_with_raw_disk_residue"]),
                       "probe leak": f(s["probe_leak"]), "utility retained": f(s["utility_retained"]),
                       "mean time (s)": s["mean_seconds"]} for m, s in b["erase_summary"].items()], hide_index=True)
        st.write("REVOKE")
        st.dataframe([{"method": m, "revoked access still served": f(s["still_served"]), "via cache": s["served_via_cache"],
                       "recall reachable": s["recall_reachable"], "via LLM probe": s["served_via_llm_probe"],
                       "mean time (s)": s["mean_seconds"]} for m, s in b["revoke_summary"].items()], hide_index=True)
