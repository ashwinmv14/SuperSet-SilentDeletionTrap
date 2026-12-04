"""ACL labels. Each artifact carries `acl` (accounts whose data it holds) and `readers` (principals allowed to read
it), materialized at write time like a RAG index captures permissions at ingestion. A reader must have CAN_READ on
every account in the label (most restrictive). Labels go stale if access changes and nobody re-labels (re_acl)."""
from residue.graph import driver

READERS_EXPR = ("[p IN $principals WHERE all(acc IN $accs WHERE "
                "EXISTS { MATCH (:Principal {pid:p})-[:CAN_READ]->(:Account {acc_id:acc}) })]")


def principals() -> list[str]:
    with driver().session() as s:
        return [r["pid"] for r in s.run("MATCH (p:Principal) RETURN p.pid AS pid ORDER BY pid")]


def readers_for(accounts) -> list[str]:
    with driver().session() as s:
        return s.run(f"RETURN {READERS_EXPR} AS r", principals=principals(), accs=list(accounts)).single()["r"]


def refresh(aids=None) -> int:
    """Recompute `readers` from current CAN_READ edges, for the given artifacts (or all)."""
    with driver().session() as s:
        return s.run(
            "MATCH (a:Artifact) WHERE $aids IS NULL OR a.aid IN $aids "
            "SET a.readers = [p IN $principals WHERE all(acc IN a.acl WHERE "
            "EXISTS { MATCH (:Principal {pid:p})-[:CAN_READ]->(:Account {acc_id:acc}) })] "
            "RETURN count(a) AS n", aids=aids, principals=principals()).single()["n"]


def readers_of(aids) -> dict:
    with driver().session() as s:
        return {r["aid"]: r["readers"] or [] for r in
                s.run("MATCH (a:Artifact) WHERE a.aid IN $aids RETURN a.aid AS aid, a.readers AS readers", aids=list(aids))}


def account_labels_of(aids) -> dict:
    with driver().session() as s:
        return {r["aid"]: r["acl"] or [] for r in
                s.run("MATCH (a:Artifact) WHERE a.aid IN $aids RETURN a.aid AS aid, a.acl AS acl", aids=list(aids))}
