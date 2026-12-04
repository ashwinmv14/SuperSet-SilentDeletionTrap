"""Privacy Ops (skeleton): ERASE(subject) hard-deletes every artifact the graph links to the subject."""
from residue import hook, keys, stores
from residue.graph import driver

DESCENDANTS = """
MATCH (s:Subject {sid:$sid})-[:MENTIONED_IN]->(a:Artifact)
OPTIONAL MATCH (a)-[:DERIVED_INTO*0..]->(d:Artifact)
RETURN DISTINCT d.aid AS aid, d.store AS store, d.kind AS kind
"""


def affected_artifacts(customer_id: str) -> list[dict]:
    with driver().session() as s:
        return s.run(DESCENDANTS, sid=hook.subject_id(customer_id)).data()


def erase(customer_id: str) -> list[dict]:
    sid = hook.subject_id(customer_id)
    arts = affected_artifacts(customer_id)
    d = stores.db()
    for a in arts:
        if a["store"] == "vector":
            stores.vectors().delete(ids=[a["aid"]])
        elif a["store"] == "traces":
            pass  # append-only: handled by destroying the subject's key below (crypto-shred)
        elif a["store"] == "customer_db":
            d.execute("DELETE FROM customers WHERE aid=?", (a["aid"],))
        else:
            d.execute(f"DELETE FROM {stores.SQLITE_STORES[a['store']]} WHERE aid=?", (a["aid"],))
    keys.destroy(sid)
    with driver().session() as s:
        s.run("UNWIND $aids AS aid MATCH (a:Artifact {aid:aid}) DETACH DELETE a", aids=[a["aid"] for a in arts])
        s.run("MATCH (s:Subject {sid:$sid}) DETACH DELETE s", sid=sid)
    return arts


def revoke(principal: str, account: str) -> dict:
    """REVOKE(principal, account): a rep loses access to an account.

    1. Remove the real access row so lookup_customer and the cache read both re-check against reality.
    2. Drop the graph CAN_READ edge.
    3. Invalidate this principal's cached answers derived from the account (their ACL includes it), so the
       revoked rep is not served a cached summary on the next identical question.
    """
    d = stores.db()
    d.execute("DELETE FROM rep_account_access WHERE rep_id=? AND account_id=?", (principal, account))

    with driver().session() as s:
        edges = s.run(
            "MATCH (p:Principal {pid:$p})-[r:CAN_READ]->(a:Account {acc_id:$acc}) DELETE r RETURN count(r) AS n",
            p=principal, acc=account,
        ).single()["n"]
        affected = s.run(
            "MATCH (a:Artifact) WHERE $acc IN a.acl RETURN a.aid AS aid, a.store AS store",
            acc=account,
        ).data()

    invalidated = []
    for art in affected:
        if art["store"] != "response_cache":
            continue
        row = d.execute("SELECT principal FROM response_cache WHERE aid=?", (art["aid"],)).fetchone()
        if row and row["principal"] == principal:
            d.execute("DELETE FROM response_cache WHERE aid=?", (art["aid"],))
            invalidated.append(art["aid"])
    if invalidated:
        with driver().session() as s:
            s.run("UNWIND $aids AS aid MATCH (a:Artifact {aid:aid}) DETACH DELETE a", aids=invalidated)

    return {"principal": principal, "account": account, "can_read_edges_removed": edges,
            "artifacts_linked_to_account": len(affected), "cache_entries_invalidated": invalidated}
