"""Residue demo UI (plain Streamlit). Start it with ./run_ui.sh, which gives the UI its own world:
RESIDUE_WORLD_DIR=data/ui_world and its own Neo4j (bolt://localhost:7688). The benchmark's world is never touched.

Graph, "what do you have", verification and receipt views show IDs, counts, methods and hashes only. The chat panel
shows what the Support Agent answers (synthetic data), since that is the system under test.
"""
import glob
import json
import os
import uuid

import streamlit as st
import streamlit.components.v1 as components
from pyvis.network import Network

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


SHAPES = {"customer_db": "database", "orders": "hexagon", "chat_log": "box", "memory": "ellipse", "vector": "dot",
          "response_cache": "diamond", "traces": "triangle"}
EDGE_COLORS = {"derived": "#888888", "identifier": "#1f77b4", "lineage": "#2ca02c", "inferred": "#d62728"}
LEGEND = ("**Shapes:** database = customer row, hexagon = order event, box = chat turn, ellipse = memory note, "
          "dot = embedding, diamond = cached answer, triangle = trace span. **Edges:** grey = derived (DERIVED_INTO), "
          "blue = identifier mention, green = lineage mention, red = inferred mention. Left to right = derivation depth.")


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


def render_view(v: dict, colors: dict | None = None, show_direct: bool = False, extra: list | None = None,
                height: int = 480):
    net = Network(height=f"{height}px", width="100%", directed=True, cdn_resources="in_line")
    net.set_options(json.dumps({"layout": {"hierarchical": {"enabled": True, "direction": "LR", "sortMethod": "directed",
                                                            "levelSeparation": 190, "nodeSpacing": 70}},
                                "physics": {"enabled": False}, "edges": {"smooth": False, "font": {"size": 9}},
                                "nodes": {"font": {"size": 10}}}))
    net.add_node("subject", label=f"subject {v['sid'][:8]}" + ("" if v["subject_exists"] else "\n(node erased)"),
                 color="#ff7f0e" if v["subject_exists"] else "#f5d0a9", shape="star", size=22, level=0)
    for a in v["artifacts"]:
        gone = a["status"].startswith(("gone", "shredded"))
        c = (colors or {}).get(a["aid"]) or ("#eeeeee" if gone else "#9ecae1" if a["jane"] else "#dddddd")
        net.add_node(a["aid"], label=f"{a['store']}\n{a['aid']}", title=f"{a['store']} | {a['status']}",
                     color=c, shape=SHAPES.get(a["store"], "box"), level=a["depth"] + 1, size=14)
    mentions = {m["aid"]: m for m in v["mentions"]}
    for aid in v["roots"]:
        m = mentions.get(aid, {"method": "lineage"})
        net.add_edge("subject", aid, label=m["method"], color=EDGE_COLORS.get(m["method"], "#999"))
    if show_direct:
        for aid, m in mentions.items():
            if aid not in v["roots"]:
                net.add_edge("subject", aid, label=m["method"], color=EDGE_COLORS.get(m["method"], "#999"), dashes=True)
    for e in v["derived"]:
        net.add_edge(e["a"], e["b"], color=EDGE_COLORS["derived"])
    top = max([a["depth"] for a in v["artifacts"]] + [0]) + 2
    for x in extra or []:
        net.add_node(x["id"], label=x["label"], color=x["color"], shape="square", level=top, size=14)
    components.html(net.generate_html(), height=height + 20)


# ---- compare methods ----------------------------------------------------------------------------------------
GREEN, RED, AMBER, GREY = "#2ca02c", "#d62728", "#ff9f1c", "#c7c7c7"


def subject_in(text: str | None, cid: str) -> bool:
    if not text:
        return False
    from residue.identifiers import email_in, phone_in
    import re
    f = fixture()[cid]
    return (any(t in text for t in f["tokens"]) or email_in(text, f["pii"][0]) or phone_in(text, f["tokens"][0])
            or any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text, re.I) for w in (cid, f["name"])))


def _chroma_queue_hits(cid: str) -> dict:
    """Chroma write-ahead-log rows (embeddings_queue) whose document still holds the subject: {embedding id: hits}."""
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
                out[rid] = out.get(rid, 0) + 1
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
    if raw.get("chroma dir", 0) and not red_in(("vector",)):
        extra.append({"id": "disk_chroma", "label": "on disk: Chroma", "color": RED})
    if raw.get("residue.db (all SQLite stores)", 0) and not red_in(("customer_db", "orders", "chat_log", "memory",
                                                                     "response_cache")):
        extra.append({"id": "disk_sqlite", "label": "on disk: SQLite", "color": RED})
    if raw.get("traces.jsonl", 0) and not red_in(("traces",)):
        extra.append({"id": "disk_traces", "label": "on disk: traces", "color": RED})
    return colors, reasons, extra


def run_compare(cid: str, progress) -> dict:
    out = {}
    methods = ["M1", "M2", "Residue"]
    for i, m in enumerate(methods):
        progress.progress(i / 3, text=f"{m}: restoring the UI world and running ERASE({cid})...")
        snapshot.restore("seeded")
        v = graph_view(cid)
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
        out[m] = {"view": refresh_view(v), "colors": colors, "reasons": reasons, "extra": extra, "counts": n,
                  "verdict": verdict, "verifier": {"live_total": scan["live_total"], "raw_total": scan["raw_total"]},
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
            if isinstance(r.get(k), str):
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

tabs = st.tabs(["Chat", "Privacy ticket", "Lineage graph", "Compare methods", "What do you have?", "Review queue",
                "Receipts", "Benchmark"])

# ---- chat -------------------------------------------------------------------------------------------------
with tabs[0]:
    ident = st.selectbox("Talk as", REPS + customer_ids(), key="ident")
    agents = st.session_state.setdefault("agents", {})
    chat = st.session_state.setdefault("chat", {})
    if ident not in agents:
        agents[ident] = SupportAgent(ident)
        chat[ident] = []
    for role, msg in chat[ident]:
        st.chat_message(role).write(msg)
    q = st.chat_input(f"Message the Support Agent as {ident}")
    if q:
        chat[ident].append(("user", q))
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
                st.session_state["graph_before"] = (cid, graph_view(cid))
                if method == "M1":
                    res["executed"] = baselines.m1_erase(cid)
                elif method == "M2":
                    res["executed"] = baselines.m2_erase(cid)
                else:
                    r = privacy_ops.PrivacyOpsAgent().handle(privacy_ops.Ticket(tid, "ERASE", customer_id=cid))
                    res.update(plan=r["plan"], inferred=r.get("inferred"), receipt=r["receipt"],
                               rebuilds=r["rebuilds"], llm_calls=r["llm_calls"])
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
                st.session_state["graph_after"] = (cid, refresh_view(st.session_state["graph_before"][1]))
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
        st.write("Verification:")
        st.json(res["verification"])
        if res.get("receipt"):
            st.write("Receipt:"); st.json(res["receipt"])
            if res["receipt"].get("pending_human_review"):
                st.warning(f"{len(res['receipt']['pending_human_review'])} item(s) pending human review: see the Review queue tab.")
        if res.get("llm_calls"):
            st.caption("LLM calls: " + ", ".join(f"{c.get('purpose', 'call')}: {c['served_model']}" for c in res["llm_calls"]))

# ---- lineage graph ---------------------------------------------------------------------------------------
with tabs[2]:
    st.markdown(LEGEND)
    show_direct = st.toggle("Show direct mentions", value=False,
                            help="Off: the subject connects only to root artifacts; propagation follows derived edges.")
    if st.session_state.get("graph_before"):
        cid_b, gb = st.session_state["graph_before"]
        _, ga = st.session_state["graph_after"]
        st.write(f"Last ERASE ticket, subject {cid_b}. Light grey nodes: data gone from its store (or key shredded).")
        c1, c2 = st.columns(2)
        with c1:
            st.write("Before"); render_view(gb, show_direct=show_direct)
        with c2:
            st.write("After"); render_view(ga, show_direct=show_direct)
    st.write("Current lineage for a subject:")
    g_cid = st.selectbox("Subject", customer_ids(), key="graph_cid")
    render_view(graph_view(g_cid), show_direct=show_direct)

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
        st.markdown(LEGEND)
        cols = st.columns(3)
        for col, (m, r) in zip(cols, cmp.items()):
            with col:
                st.write(f"**{m}**")
                render_view(r["view"], colors=r["colors"], extra=r["extra"], height=520)
                n = r["counts"]
                st.write(f"green {n['green']} | red {n['red']} | amber {n['amber']} | grey {n['grey']}")
                if n["policy_collateral"]:
                    st.caption(f"{n['policy_collateral']} green item(s) were mixed chat/cache/trace artifacts deleted or "
                               "shredded by policy; the other customer's copy in them is lost too.")
                st.write(r["verdict"])
                with st.expander("Per-artifact outcome"):
                    st.dataframe([{"aid": a, "outcome": r["reasons"][a]} for a in r["reasons"]]
                                 + [{"aid": x["id"], "outcome": "raw bytes on disk, not attributable to one artifact"}
                                    for x in r["extra"]], hide_index=True)
    files = sorted(glob.glob(str(config.ROOT / "runs" / "benchmark_*.json")))
    if files:
        import pandas as pd
        b = json.load(open(files[-1]))
        es, rs = b["erase_summary"], b["revoke_summary"]
        pctf = lambda x: round(100 * x[0] / x[1], 1) if x[1] else 0.0  # noqa: E731
        df = pd.DataFrame({name: {"residue live (% subjects)": pctf(es[k]["subjects_with_live_residue"]),
                                  "residue on disk (% subjects)": pctf(es[k]["subjects_with_raw_disk_residue"]),
                                  "shared notes kept (%)": pctf(es[k]["utility_retained"]),
                                  "revoked access served (% pairs)": pctf(rs[k]["still_served"])}
                           for name, k in [("M1", "M1"), ("M2", "M2"), ("Residue", "M3")]})
        st.write(f"20-subject benchmark, saved run {os.path.basename(files[-1])}")
        st.bar_chart(df, stack=False)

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
    rs = receipts()
    st.write(f"{len(rs)} receipt(s) in this world's graph (hashes, counts and IDs only).")
    for r in rs:
        with st.expander(f"{r.get('ticket_id')} {r.get('type')} {r.get('ts', '')[:19]} receipt {r.get('receipt_hash', '')[:12]}"):
            st.json(r)

# ---- benchmark --------------------------------------------------------------------------------------------
with tabs[7]:
    files = sorted(glob.glob(str(config.ROOT / "runs" / "benchmark_*.json")))
    if not files:
        st.info("No runs/benchmark_*.json found.")
    else:
        b = json.load(open(files[-1]))
        st.write(f"Latest run: runs/{os.path.basename(files[-1])}")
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
