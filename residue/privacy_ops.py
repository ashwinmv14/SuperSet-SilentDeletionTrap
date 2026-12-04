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
