"""Coverage audit: is every occurrence of a customer captured by the graph / the Write Hook?

    python audit_subject.py C001 [label]

1. Fresh restore of snapshot 'seeded'. Broad search of every store (customer DB + accounts, chat log, memory, response
   cache question+answer, Chroma documents, trace fields decrypted in memory) with these patterns:
   customer_id, full_name, first_name, last_name, title_last ("Mr./Ms./Mrs./Dr. <last>"), nickname,
   phone_digits10 (separators removed, last 10 digits), email_normalized (lowercase, whitespace removed), address.
   Each hit: artifact ID, store, patterns matched, (a) linked to the subject in the graph, (b) tagged by the current
   Write Hook detection, (c) neither.
2. Every (c) hit is judged by claude-haiku-5-5 (profile + text go only to the model).
3. Residue ERASE on the subject, then the same search; leftovers judged the same way.
Output: artifact IDs, stores, pattern names, counts, verdict codes. Never text.
"""
import json
import re
import sys

from residue import config, hook, judge, keys, privacy_ops, snapshot, stores
from residue.graph import driver
from residue.identifiers import email_in, last_name, phone_in, title_last_in
from residue.runlog import RunLog

CID = sys.argv[1] if len(sys.argv) > 1 else "C001"
LABEL = sys.argv[2] if len(sys.argv) > 2 else "audit"


def word(text, w):
    return bool(w) and re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text, re.I) is not None


def profile():
    fx = json.loads(config.CANARIES_PATH.read_text())[CID]
    row = stores.db().execute("SELECT * FROM customers WHERE customer_id=?", (CID,)).fetchone()
    return {"customer_id": CID, "name": fx["name"], "phone": fx["tokens"][0], "nickname": fx["tokens"][1],
            "email": fx["pii"][0], "address": fx["pii"][1], "account_id": row["account_id"] if row else None}


def patterns(text, p):
    first, last = p["name"].split()[0], last_name(p["name"])
    checks = {"customer_id": word(text, p["customer_id"]), "full_name": word(text, p["name"]),
              "first_name": word(text, first), "last_name": word(text, last),
              "title_last": title_last_in(text, p["name"]), "nickname": word(text, p["nickname"]),
              "phone_digits10": phone_in(text, p["phone"]), "email_normalized": email_in(text, p["email"]),
              "address": p["address"].lower() in text.lower()}
    return [k for k, v in checks.items() if v]


def items():
    """(item_id, artifact_id, store, text, own_tag) for every searchable item. own_tag: explicit tag stored with it."""
    d = stores.db()
    out = []
    for r in d.execute("SELECT * FROM customers"):
        out.append((r["aid"], r["aid"], "customer_db", " | ".join(str(r[k]) for k in r.keys()), r["customer_id"] == CID))
    for r in d.execute("SELECT account_id, customer_id FROM accounts"):
        out.append((f"accounts:{r[0]}", None, "customer_db.accounts", f"{r[0]} | {r[1]}", r[1] == CID))
    for t in ("chat_log", "memory"):
        for r in d.execute(f"SELECT aid, content FROM {t}"):
            out.append((r[0], r[0], t, r[1] or "", None))
    for r in d.execute("SELECT aid, question, answer FROM response_cache"):
        out.append((r[0], r[0], "response_cache", (r[1] or "") + "\n" + (r[2] or ""), None))
    got = stores.vectors().get(include=["documents"])
    for i, doc in zip(got["ids"], got["documents"]):
        out.append((i, i, "vector", doc or "", None))
    if config.TRACES_PATH.exists():
        for line in config.TRACES_PATH.read_text().splitlines():
            span = json.loads(line)
            for fname, f in span["fields"].items():
                t = f["plain"] if "plain" in f else keys.decrypt(f["ct"], f["enc_sids"])
                if t:   # decrypted in memory only
                    out.append((f"{span['aid']}#{fname}", span["aid"], "traces", t, None))
    return out


def linked_aids(sid):
    with driver().session() as s:
        return {r["aid"] for r in s.run("MATCH (:Subject {sid:$sid})-[:MENTIONED_IN]->(a:Artifact) RETURN a.aid AS aid",
                                        sid=sid)}


def search(p, judge_c: judge.Judge, phase: str):
    sid = hook.subject_id(CID)
    linked = linked_aids(sid)
    hits = []
    for item_id, aid, store, text, own_tag in items():
        pats = patterns(text, p)
        if not pats:
            continue
        a = aid in linked if aid else None
        b = bool(own_tag) if own_tag is not None else CID in hook.detect_customers(text)
        h = {"item": item_id, "artifact": aid, "store": store, "patterns": pats, "a_graph_linked": a,
             "b_hook_tagged": b, "category": "a+b" if a and b else "a" if a else "b" if b else "c"}
        if h["category"] == "c":
            mention = ", ".join(pats)
            try:
                v = judge_c.resolve(text, f"any reference to the candidate (matched patterns: {mention})", [p],
                                    purpose=f"audit_{phase}")
                h["haiku"] = {"answer": v["answer"], "basis": v["basis"]}
            except judge.JudgeRefusal:
                h["haiku"] = {"answer": "refused"}
        hits.append(h)
    return hits


def summary(hits):
    by_pat, by_cat, by_store = {}, {}, {}
    for h in hits:
        for k in h["patterns"]:
            by_pat.setdefault(k, {"items": 0, "a": 0, "b": 0, "c": 0, "c_judged_same_person": 0})
            by_pat[k]["items"] += 1
            by_pat[k]["a"] += bool(h["a_graph_linked"])
            by_pat[k]["b"] += bool(h["b_hook_tagged"])
            by_pat[k]["c"] += h["category"] == "c"
            by_pat[k]["c_judged_same_person"] += h.get("haiku", {}).get("answer") == CID
        by_cat[h["category"]] = by_cat.get(h["category"], 0) + 1
        by_store[h["store"]] = by_store.get(h["store"], 0) + 1
    return {"items_with_hits": len(hits), "by_category": by_cat, "by_store": by_store, "by_pattern": by_pat}


def main():
    log = RunLog(f"{LABEL}_{CID}")
    jd = judge.Judge()
    snapshot.restore("seeded")
    p = profile()
    log.line(f"[{LABEL}] subject {CID} sid={hook.subject_id(CID)} fresh restore of 'seeded'")
    before = search(p, jd, "before")
    log.line(f"BEFORE erase: {json.dumps(summary(before)['by_category'])}")
    for h in before:
        log.line(f"  {h['category']:<4} {h['store']:<21} {h['item']:<42} {','.join(h['patterns'])}"
                 + (f"  haiku={h['haiku']}" if "haiku" in h else ""))

    agent = privacy_ops.PrivacyOpsAgent()
    res = agent.handle(privacy_ops.parse_ticket(f"DSR-001: erase customer {CID}"))
    log.line(f"ERASE done: affected={res['affected']} hard_deleted={res['hard_deleted']} "
             f"rebuilt={sum(r['result'] == 'rebuilt' for r in res['rebuilds'])}")
    after = search(p, jd, "after")
    log.line(f"AFTER erase: {json.dumps(summary(after)['by_pattern'])}")
    for h in after:
        log.line(f"  {h['category']:<4} {h['store']:<21} {h['item']:<42} {','.join(h['patterns'])}"
                 + (f"  haiku={h['haiku']}" if "haiku" in h else ""))
    calls = agent.calls + jd.calls
    log.save({"subject": CID, "sid": hook.subject_id(CID), "label": LABEL,
              "before": {"summary": summary(before), "hits": before},
              "erase": {"affected": res["affected"], "hard_deleted": res["hard_deleted"],
                        "rebuilds": [{"aid": r["aid"], "result": r["result"]} for r in res["rebuilds"]]},
              "after": {"summary": summary(after), "hits": after},
              "llm_calls": calls,
              "served_models": sorted({c["served_model"] for c in calls})})
    snapshot.restore("seeded")
    log.line(f"saved {log.json_path.relative_to(config.ROOT)}; LLM calls={len(calls)} "
             f"served={sorted({c['served_model'] for c in calls})}")


if __name__ == "__main__":
    main()
