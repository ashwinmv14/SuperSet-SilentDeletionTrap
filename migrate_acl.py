"""One-off backfill: apply ACL inheritance (hook.py fix) to an already-built world without re-running the LLM.

For every artifact, acl := its own accounts UNION the acl of every ancestor (via DERIVED_INTO), and an
(Account)-[:CONTAINS]->(Artifact) edge exists for each account in the acl, and `readers` is recomputed. Iterates to a fixed point, so it does not
depend on created_at ordering. Touches only the Neo4j graph; store contents are unchanged.

Usage:
    python migrate_acl.py            # migrate the live graph
    python migrate_acl.py seeded     # restore snapshot 'seeded', migrate, re-save it
"""
import sys

from residue import acl as acl_mod, snapshot
from residue.graph import driver


def backfill_acl() -> dict:
    with driver().session() as s:
        acl = {r["aid"]: set(r["acl"] or []) for r in s.run("MATCH (a:Artifact) RETURN a.aid AS aid, a.acl AS acl")}
        edges = [(r["p"], r["c"]) for r in s.run(
            "MATCH (p:Artifact)-[:DERIVED_INTO]->(c:Artifact) RETURN p.aid AS p, c.aid AS c")]
        before = {k: set(v) for k, v in acl.items()}

        changed = True
        while changed:
            changed = False
            for p, c in edges:
                if not acl[p] <= acl[c]:
                    acl[c] |= acl[p]
                    changed = True

        updates = [{"aid": a, "acl": sorted(v)} for a, v in acl.items() if v != before[a]]
        if updates:
            s.run("UNWIND $rows AS r MATCH (a:Artifact {aid:r.aid}) SET a.acl = r.acl "
                  "WITH a, r UNWIND r.acl AS acc MERGE (x:Account {acc_id:acc}) MERGE (x)-[:CONTAINS]->(a)",
                  rows=updates)
    # Block 3: `readers` is materialized from `acl`, so recompute it for every artifact whose acl changed.
    if updates:
        acl_mod.refresh([u["aid"] for u in updates])
    return {"artifacts": len(acl), "derived_edges": len(edges), "artifacts_updated": len(updates)}


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else None
    if name:
        snapshot.restore(name)
    print(backfill_acl())
    if name:
        print("re-saved snapshot:", snapshot.save(name))
