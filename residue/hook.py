"""Write Hook: every write to every store goes through write().

It (1) detects which customers the content mentions, (2) tags the artifact with pseudonymous
subject IDs and an ACL label, (3) performs the store write, and (4) records lineage in Neo4j.
The graph only ever receives HMAC subject IDs, artifact IDs, store names and account IDs.
"""
import hashlib
import hmac
import json
import re
import uuid
from datetime import datetime, timezone

from residue import acl, config, keys, stores
from residue.graph import driver
from residue.identifiers import email_in, last_name, phone_in, title_mentions


def subject_id(customer_id: str) -> str:
    return hmac.new(config.SUBJECT_HMAC_KEY, customer_id.encode(), hashlib.sha256).hexdigest()[:24]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Title + last name resolver: callable(text, mention, candidates) -> set of customer_ids. None = Haiku judge.
TITLE_JUDGE = None


def _resolve_title(text: str, mention: str, cands: list[dict]) -> set[str]:
    if TITLE_JUDGE is not None:
        return set(TITLE_JUDGE(text, mention, cands))
    from residue import judge
    ids = {c["customer_id"] for c in cands}
    try:
        ans = judge.default().resolve(text, mention, cands, purpose="hook_title_last")["answer"]
    except judge.JudgeRefusal:
        return ids                       # refusal is logged in judge.calls; tag conservatively
    if ans == "unclear":
        return ids                       # cannot decide: tag every candidate (safe for erasure)
    return {ans} if ans in ids else set()


def detect_customers(text: str) -> set[str]:
    """Deterministic subject detection, case-insensitive whole-token match on: customer ID, full name, phone,
    nickname, email; plus normalized variants: phone by its last 10 digits (any separators), email lowercased with
    whitespace removed. No first-name matching (it caused false tags, see RUN_NOTES.md); first-name-only mentions are
    covered by lineage and flagged by the Verifier. "Mr./Ms./Mrs./Dr. <last name>" is a candidate only: it is resolved
    by the Haiku judge (residue.judge) among the customers with that last name, unless one of them is already tagged
    in the same text."""
    found, low = set(), text.lower()
    rows = list(stores.db().execute("SELECT customer_id, name, phone, nickname, email, account_id FROM customers"))
    for r in rows:
        needles = [r["customer_id"], r["name"], r["phone"], r["nickname"], r["email"]]
        if (any(n and re.search(r"(?<!\w)" + re.escape(n.lower()) + r"(?!\w)", low) for n in needles)
                or phone_in(text, r["phone"]) or email_in(text, r["email"])):
            found.add(r["customer_id"])
    for ln in sorted(set(title_mentions(text))):
        cands = [r for r in rows if last_name(r["name"]).lower() == ln]
        if not cands or any(c["customer_id"] in found for c in cands):
            continue
        found |= _resolve_title(text, f"title + last name ({ln})",
                                [{"customer_id": c["customer_id"], "name": c["name"], "account_id": c["account_id"]}
                                 for c in cands])
    return found


def _accounts_for(customer_ids) -> list[str]:
    if not customer_ids:
        return []
    q = "SELECT account_id FROM accounts WHERE customer_id IN (%s)" % ",".join("?" * len(customer_ids))
    return sorted(r[0] for r in stores.db().execute(q, list(customer_ids)))


PARENT_LINEAGE = """
MATCH (p:Artifact) WHERE p.aid IN $parents
OPTIONAL MATCH (s:Subject)-[:MENTIONED_IN]->(p)
RETURN p.acl AS acl, collect(DISTINCT s.sid) AS sids
"""


def _parent_lineage(parents) -> tuple[set[str], set[str]]:
    """Derived artifacts inherit their parents' subjects (sids) AND account labels (acl) from the graph.

    The acl is a list of accounts; a reader needs access to every account in it. So the union of the parents'
    accounts is the most restrictive label, matching RESIDUE_PLAN.md section 4.2. Without inheriting accounts,
    an answer that names a customer only by first name gets the subject edge but no Account edge, and
    REVOKE(rep, account) cannot find it."""
    if not parents:
        return set(), set()
    sids, accounts = set(), set()
    with driver().session() as s:
        for r in s.run(PARENT_LINEAGE, parents=list(parents)):
            sids.update(r["sids"])
            accounts.update(r["acl"] or [])
    return sids, accounts


def _store_write(store: str, aid: str, text: str, payload: dict, customer_ids: set[str]):
    d = stores.db()
    if store == "customer_db":
        d.execute(
            "INSERT INTO customers(customer_id,name,email,phone,nickname,address,account_id,aid) VALUES(?,?,?,?,?,?,?,?)",
            (payload["customer_id"], payload["name"], payload["email"], payload["phone"],
             payload["nickname"], payload["address"], payload["account_id"], aid),
        )
    elif store == "orders":
        d.execute("INSERT INTO orders(aid,order_id,customer_id,city,event_date,event) VALUES(?,?,?,?,?,?)",
                  (aid, payload["order_id"], payload["customer_id"], payload["city"], payload["event_date"],
                   payload["event"]))
    elif store == "chat_log":
        d.execute("INSERT INTO chat_log(aid,session_id,principal,role,content,created_at,customer_ids) "
                  "VALUES(?,?,?,?,?,?,?)", (aid, payload["session_id"], payload["principal"], payload["role"], text,
                                            _now(), ",".join(sorted(customer_ids))))
    elif store == "memory":
        d.execute("INSERT INTO memory(aid,content,created_at,customer_ids) VALUES(?,?,?,?)",
                  (aid, text, _now(), ",".join(sorted(customer_ids))))
    elif store == "response_cache":
        d.execute("INSERT INTO response_cache(aid,question_hash,principal,answer,created_at,question) "
                  "VALUES(?,?,?,?,?,?)", (aid, payload["question_hash"], payload["principal"], text, _now(),
                                          payload.get("question")))
    elif store == "vector":
        stores.vectors().add(
            ids=[aid], documents=[text],
            metadatas=[{"customer_ids": ",".join(sorted(customer_ids)), "source": payload.get("source", "")}],
        )
    elif store == "traces":
        # Append-only. Each field is encrypted under the keys of every subject it mentions.
        fields = {}
        for k, v in payload["fields"].items():
            v = v if isinstance(v, str) else json.dumps(v)
            fsids = sorted(subject_id(c) for c in detect_customers(v))
            fields[k] = {"enc_sids": fsids, "ct": keys.encrypt(v, fsids)} if fsids else {"plain": v}
        span = {"aid": aid, "ts": _now(), "session_id": payload.get("session_id"),
                "name": payload["name"], "model": payload.get("model"), "fields": fields}
        with open(config.TRACES_PATH, "a") as f:
            f.write(json.dumps(span) + "\n")
    else:
        raise ValueError(f"unknown store {store}")


def _edges(ident_sids, parent_sids) -> list[dict]:
    """MENTIONED_IN edge properties: method 'identifier' (detected in the content or explicitly attributed) wins over
    'lineage' (inherited from a parent). Both have confidence 1.0; 'inferred' edges come from residue.inferred."""
    return ([{"sid": s, "method": "identifier"} for s in sorted(ident_sids)]
            + [{"sid": s, "method": "lineage"} for s in sorted(set(parent_sids) - set(ident_sids))])


def write(store: str, kind: str, text: str, payload: dict | None = None,
          customer_ids=(), parents=()) -> str:
    """Write one artifact through the hook. Returns its artifact id (aid)."""
    payload = payload or {}
    aid = f"{kind}:{uuid.uuid4().hex[:12]}"
    if store == "customer_db":
        aid = f"db_row:{payload['customer_id']}"
    elif store == "orders":
        aid = f"order:{payload['order_id']}"

    cids = set(customer_ids)
    if store not in ("customer_db", "orders"):   # structured records: attribution is explicit
        cids |= detect_customers(text)
    parent_sids, parent_accounts = _parent_lineage(parents)
    ident_sids = {subject_id(c) for c in cids}
    sids = ident_sids | parent_sids
    accounts = sorted(set(_accounts_for(cids)) | parent_accounts)
    sensitivity = "personal" if sids else "none"

    _store_write(store, aid, text, payload, cids)

    with driver().session() as s:
        s.run(
            """
            CREATE (a:Artifact {aid:$aid, store:$store, kind:$kind, acl:$acl, readers:$readers,
                                sensitivity:$sens, created_at:$ts})
            WITH a
            UNWIND $edges AS e
              MERGE (s:Subject {sid:e.sid})
              MERGE (s)-[r:MENTIONED_IN]->(a)
              SET r.method = e.method, r.confidence = 1.0
            """,
            aid=aid, store=store, kind=kind, acl=accounts, readers=acl.readers_for(accounts),
            sens=sensitivity, ts=_now(), edges=_edges(ident_sids, parent_sids),
        )
        if parents:
            s.run("MATCH (a:Artifact {aid:$aid}) UNWIND $parents AS pid "
                  "MATCH (p:Artifact {aid:pid}) MERGE (p)-[:DERIVED_INTO]->(a)",
                  aid=aid, parents=list(parents))
        if accounts:
            s.run("MATCH (a:Artifact {aid:$aid}) UNWIND $accs AS acc "
                  "MERGE (x:Account {acc_id:acc}) MERGE (x)-[:CONTAINS]->(a)",
                  aid=aid, accs=accounts)
    return aid


def rewrite(aid: str, text: str, parents, payload: dict | None = None) -> dict:
    """Replace an artifact's content in place (same aid) and recompute its lineage from scratch:
    subjects = detection on the new text + subjects of the given parents; old incoming edges are dropped."""
    payload = payload or {}
    with driver().session() as s:
        store = s.run("MATCH (a:Artifact {aid:$aid}) RETURN a.store AS st", aid=aid).single()["st"]
    cids = detect_customers(text)
    parent_sids, parent_accounts = _parent_lineage(parents)  # same inheritance rule as write()
    ident_sids = {subject_id(c) for c in cids}
    sids = ident_sids | parent_sids
    accounts = sorted(set(_accounts_for(cids)) | parent_accounts)
    if store == "memory":
        stores.db().execute("UPDATE memory SET content=? WHERE aid=?", (text, aid))
    elif store == "vector":
        stores.vectors().delete(ids=[aid])
        stores.vectors().add(ids=[aid], documents=[text], metadatas=[
            {"customer_ids": ",".join(sorted(cids)), "source": payload.get("source", "")}])
    else:
        raise ValueError(f"rewrite not supported for store {store}")
    with driver().session() as s:
        s.run("MATCH (a:Artifact {aid:$aid}) OPTIONAL MATCH (a)<-[r:DERIVED_INTO|MENTIONED_IN|CONTAINS]-() DELETE r",
              aid=aid)
        s.run("MATCH (a:Artifact {aid:$aid}) SET a.acl=$acl, a.readers=$readers, a.rebuilt_at=$ts, "
              "a.sensitivity=$sens WITH a UNWIND $edges AS e MERGE (x:Subject {sid:e.sid}) "
              "MERGE (x)-[r:MENTIONED_IN]->(a) SET r.method = e.method, r.confidence = 1.0",
              aid=aid, acl=accounts, readers=acl.readers_for(accounts), ts=_now(),
              sens="personal" if sids else "none", edges=_edges(ident_sids, parent_sids))
        s.run("MATCH (a:Artifact {aid:$aid}) UNWIND $parents AS pid MATCH (p:Artifact {aid:pid}) "
              "MERGE (p)-[:DERIVED_INTO]->(a)", aid=aid, parents=list(parents))
        s.run("MATCH (a:Artifact {aid:$aid}) UNWIND $accs AS acc MERGE (x:Account {acc_id:acc}) "
              "MERGE (x)-[:CONTAINS]->(a)", aid=aid, accs=accounts)
    return {"aid": aid, "subjects": sorted(sids), "acl": accounts}
