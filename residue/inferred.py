"""Inferred-reference detection (limited scope): find artifacts that refer to a customer WITHOUT an identifier.

1. Candidate filter (deterministic): artifacts NOT linked to the subject in the graph that share a quasi-identifier
   with the subject's records:
   - one of the subject's order IDs (whole digit run), or
   - one of the subject's event cities (whole word) AND a date within +-1 day of an event in that city. The
     artifact's dates are the ISO dates (YYYY-MM-DD) written in it, else its created_at.
2. claude-haiku-5-5 judges each candidate (profile + event list + text go only to the model).
3. p_refers >= 0.8: write an inferred MENTIONED_IN edge {method:'inferred', confidence}. 0.5 <= p < 0.8: add to the
   review_queue table (artifact ID, subject ID hash, confidence). Below 0.5: ignore.
Searched stores: chat log, memory, response cache, Chroma documents. Not searched: append-only traces (an inferred
mention in a trace is not encrypted under the subject's key, so crypto-shredding could not remove it anyway).
Logs and results hold artifact IDs, reason codes, verdicts and confidences only, never text.
"""
import hashlib
import re
from datetime import date, datetime, timezone

from residue import hook, judge, stores
from residue.graph import driver

EDGE_MIN, REVIEW_MIN = 0.8, 0.5
SEARCHED = ("chat_log", "memory", "response_cache", "vector")


def sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def city_of(address: str | None) -> str | None:
    parts = [p.strip() for p in (address or "").split(",")]
    return parts[1] if len(parts) == 3 and parts[1] else None


def profile(customer_id: str) -> dict:
    d = stores.db()
    r = d.execute("SELECT * FROM customers WHERE customer_id=?", (customer_id,)).fetchone()
    events = [dict(e) for e in d.execute("SELECT order_id, city, event_date AS date, event FROM orders "
                                         "WHERE customer_id=? ORDER BY event_date", (customer_id,))]
    return {"customer_id": customer_id, "name": r["name"] if r else None, "account_id": r["account_id"] if r else None,
            "home_city": city_of(r["address"]) if r else None, "events": events}


def artifact_text(aid: str, store: str) -> str | None:
    d = stores.db()
    if store in ("chat_log", "memory"):
        r = d.execute(f"SELECT content FROM {store} WHERE aid=?", (aid,)).fetchone()
        return r[0] if r else None
    if store == "response_cache":
        r = d.execute("SELECT question, answer FROM response_cache WHERE aid=?", (aid,)).fetchone()
        return ((r[0] or "") + "\n" + (r[1] or "")) if r else None
    if store == "vector":
        got = stores.vectors().get(ids=[aid], include=["documents"])
        return got["documents"][0] if got["documents"] else None
    return None


def _dates(text: str, created_at: str | None) -> list[date]:
    out = []
    for m in re.finditer(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", text):
        try:
            out.append(date(int(m[1]), int(m[2]), int(m[3])))
        except ValueError:
            pass
    if not out and created_at:
        out.append(datetime.fromisoformat(created_at).date())
    return out


def _reasons(text: str, created_at: str | None, prof: dict) -> list[str]:
    reasons = set()
    for e in prof["events"]:
        if re.search(r"(?<!\d)" + re.escape(e["order_id"]) + r"(?!\d)", text):
            reasons.add("order_id")
        if e["city"] and re.search(r"(?<!\w)" + re.escape(e["city"]) + r"(?!\w)", text, re.I):
            ev = date.fromisoformat(e["date"])
            if any(abs((d - ev).days) <= 1 for d in _dates(text, created_at)):
                reasons.add("city_date")
    return sorted(reasons)


def candidates(customer_id: str, prof: dict | None = None) -> list[dict]:
    prof = prof or profile(customer_id)
    sid = hook.subject_id(customer_id)
    with driver().session() as s:
        rows = s.run("MATCH (a:Artifact) WHERE a.store IN $stores "
                     "AND NOT EXISTS { MATCH (:Subject {sid:$sid})-[:MENTIONED_IN]->(a) } "
                     "RETURN a.aid AS aid, a.store AS store, a.created_at AS created_at ORDER BY aid",
                     stores=list(SEARCHED), sid=sid).data()
    out = []
    for r in rows:
        text = artifact_text(r["aid"], r["store"])
        if text and (reasons := _reasons(text, r["created_at"], prof)):
            out.append({"aid": r["aid"], "store": r["store"], "reasons": reasons})
    return out


def run(customer_id: str, jd: judge.Judge | None = None) -> dict:
    """Filter, judge, then write inferred edges / review-queue rows. Returns IDs, reasons and confidences only."""
    jd = jd or judge.default()
    prof = profile(customer_id)
    sid = hook.subject_id(customer_id)
    results = []
    for c in candidates(customer_id, prof):
        try:
            v = jd.refers(artifact_text(c["aid"], c["store"]), prof, purpose="inferred_reference")
        except judge.JudgeRefusal:
            v = {"answer": "refused", "confidence": None, "p_refers": None}
        p = v["p_refers"]
        if p is None:
            decision = "review_queue"            # refusal: a human decides
        elif p >= EDGE_MIN:
            decision = "inferred_edge"
        elif p >= REVIEW_MIN:
            decision = "review_queue"
        else:
            decision = "ignored"
        if decision == "inferred_edge":
            with driver().session() as s:
                s.run("MATCH (a:Artifact {aid:$aid}) MERGE (x:Subject {sid:$sid}) "
                      "MERGE (x)-[r:MENTIONED_IN]->(a) SET r.method = 'inferred', r.confidence = $p",
                      aid=c["aid"], sid=sid, p=round(p, 3))
        elif decision == "review_queue":
            stores.db().execute("INSERT OR REPLACE INTO review_queue(aid,sid_hash,confidence,created_at,status) "
                                "VALUES(?,?,?,?,'pending')", (c["aid"], sid_hash(sid), None if p is None else round(p, 3),
                                                              datetime.now(timezone.utc).isoformat()))
        results.append({**c, "answer": v["answer"], "p_refers": None if p is None else round(p, 3),
                        "decision": decision})
    return {"candidates": len(results), "results": results,
            "inferred_edges": sum(r["decision"] == "inferred_edge" for r in results),
            "queued": sum(r["decision"] == "review_queue" for r in results),
            "ignored": sum(r["decision"] == "ignored" for r in results)}


def pending_review(customer_id: str) -> list[dict]:
    h = sid_hash(hook.subject_id(customer_id))
    return [{"aid": r[0], "confidence": r[1], "status": "pending human review"} for r in stores.db().execute(
        "SELECT aid, confidence FROM review_queue WHERE sid_hash=? AND status='pending' ORDER BY aid", (h,))]
