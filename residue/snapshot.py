"""Snapshot / restore the whole world: SQLite stores (incl. keys table), Chroma dir, traces, canary fixture, Neo4j graph.

The graph is exported as JSON (nodes by label + key property, relationships by type + endpoint keys).
world_digest() gives counts plus content hashes so a restore can be checked exactly.
"""
import hashlib
import json
import shutil

from residue import config, stores
from residue.graph import driver

NODE_KEY = {"Subject": "sid", "Artifact": "aid", "Principal": "pid", "Account": "acc_id", "Receipt": "receipt_hash"}
FILES = [config.DB_PATH, config.TRACES_PATH, config.CANARIES_PATH]


def _export_graph() -> dict:
    with driver().session() as s:
        nodes = s.run("MATCH (n) RETURN labels(n)[0] AS label, properties(n) AS props").data()
        rels = s.run("MATCH (a)-[r]->(b) RETURN labels(a)[0] AS la, a[CASE labels(a)[0] "
                     + " ".join(f"WHEN '{l}' THEN '{k}'" for l, k in NODE_KEY.items())
                     + " END] AS ka, type(r) AS type, labels(b)[0] AS lb, b[CASE labels(b)[0] "
                     + " ".join(f"WHEN '{l}' THEN '{k}'" for l, k in NODE_KEY.items())
                     + " END] AS kb, properties(r) AS props").data()
    nodes.sort(key=lambda n: (n["label"], str(n["props"].get(NODE_KEY[n["label"]]))))
    rels.sort(key=lambda r: (r["la"], str(r["ka"]), r["type"], r["lb"], str(r["kb"])))
    for r in rels:
        if not r["props"]:
            del r["props"]   # keeps the export (and its hash) identical for relationships without properties
    return {"nodes": nodes, "rels": rels}


def _import_graph(g: dict):
    with driver().session() as s:
        s.run("MATCH (n) DETACH DELETE n")
        for label in NODE_KEY:
            rows = [n["props"] for n in g["nodes"] if n["label"] == label]
            if rows:
                s.run(f"UNWIND $rows AS p CREATE (n:{label}) SET n = p", rows=rows)
        groups = {}
        for r in g["rels"]:
            groups.setdefault((r["la"], r["type"], r["lb"]), []).append({"ka": r["ka"], "kb": r["kb"],
                                                                          "props": r.get("props") or {}})
        for (la, t, lb), rows in groups.items():
            s.run(f"UNWIND $rows AS r MATCH (a:{la} {{{NODE_KEY[la]}: r.ka}}), (b:{lb} {{{NODE_KEY[lb]}: r.kb}}) "
                  f"CREATE (a)-[x:{t}]->(b) SET x = r.props", rows=rows)


def save(name: str) -> str:
    dest = config.SNAPSHOT_DIR / name
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    stores.close()
    for f in FILES:
        if f.exists():
            shutil.copy2(f, dest / f.name)
    shutil.copytree(config.CHROMA_DIR, dest / "chroma_data")
    (dest / "graph.json").write_text(json.dumps(_export_graph()))
    return str(dest.relative_to(config.ROOT))


def restore(name: str):
    src = config.SNAPSHOT_DIR / name
    if not src.exists():
        raise FileNotFoundError(f"no snapshot {name}")
    stores.close()
    for f in FILES:
        f.unlink(missing_ok=True)
        if (src / f.name).exists():
            shutil.copy2(src / f.name, f)
    shutil.rmtree(config.CHROMA_DIR, ignore_errors=True)
    shutil.copytree(src / "chroma_data", config.CHROMA_DIR)
    _import_graph(json.loads((src / "graph.json").read_text()))


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def world_digest() -> dict:
    """Counts + content hashes of every store. Contains no personal data."""
    d = stores.db()
    out = {}
    for (t,) in d.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        rows = [tuple(r) for r in d.execute(f"SELECT * FROM {t}")]
        rows = sorted(rows, key=repr)
        out[f"sqlite.{t}"] = {"count": len(rows), "hash": _h([repr(r) for r in rows])}
    got = stores.vectors().get(include=["documents", "metadatas", "embeddings"])
    items = sorted(zip(got["ids"], got["documents"], got["metadatas"],
                       [[round(float(x), 5) for x in e] for e in got["embeddings"]]), key=lambda x: x[0])
    out["chroma"] = {"count": len(items), "hash": _h(items)}
    lines = config.TRACES_PATH.read_text().splitlines() if config.TRACES_PATH.exists() else []
    out["traces"] = {"count": len(lines), "hash": _h(lines)}
    g = _export_graph()
    for label in NODE_KEY:
        out[f"graph.{label}"] = {"count": sum(n["label"] == label for n in g["nodes"])}
    out["graph.rels"] = {"count": len(g["rels"]), "hash": _h(g)}
    return out
