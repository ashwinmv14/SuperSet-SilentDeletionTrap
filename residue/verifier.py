"""Verifier (skeleton): scan every store for a subject's canary tokens.

Two levels per store: live copies (what the store's query API returns) and raw bytes on disk
(deleted data can survive in SQLite free pages or Chroma's write-ahead log).
"""
import json
import os

from residue import config, hook, keys, stores


def _raw_hits(paths, token: str) -> int:
    n, t = 0, token.encode()
    for p in paths:
        if os.path.isfile(p):
            with open(p, "rb") as f:
                n += f.read().count(t)
    return n


def _trace_hits(tokens) -> int:
    """Token matches in trace fields that are still readable (plain, or decryptable with surviving keys)."""
    if not config.TRACES_PATH.exists():
        return 0
    n = 0
    for line in config.TRACES_PATH.read_text().splitlines():
        for f in json.loads(line)["fields"].values():
            text = f["plain"] if "plain" in f else keys.decrypt(f["ct"], f["enc_sids"])
            if text:
                n += sum(t in text for t in tokens)
    return n


def scan(customer_id: str) -> dict:
    tokens = json.loads(config.CANARIES_PATH.read_text())[customer_id]["tokens"]
    d = stores.db()
    live = {}
    for store, table in stores.SQLITE_STORES.items():
        cols = [c[1] for c in d.execute(f"PRAGMA table_info({table})")]
        where = " OR ".join(f"CAST({c} AS TEXT) LIKE ?" for c in cols)
        n = 0
        for t in tokens:
            n += d.execute(f"SELECT count(*) FROM {table} WHERE {where}", [f"%{t}%"] * len(cols)).fetchone()[0]
        live[store] = n
    got = stores.vectors().get(include=["documents", "metadatas"])
    live["vector"] = sum(
        1 for t in tokens for doc, md in zip(got["documents"], got["metadatas"]) if t in (doc or "") or t in json.dumps(md)
    )

    live["traces"] = _trace_hits(tokens)

    sqlite_files = [str(config.DB_PATH), str(config.DB_PATH) + "-wal"]
    chroma_files = [os.path.join(r, f) for r, _, fs in os.walk(config.CHROMA_DIR) for f in fs]
    raw = {"residue.db (all SQLite stores)": sum(_raw_hits(sqlite_files, t) for t in tokens),
           "chroma dir": sum(_raw_hits(chroma_files, t) for t in tokens),
           "traces.jsonl": sum(_raw_hits([str(config.TRACES_PATH)], t) for t in tokens)}
    return {"sid": hook.subject_id(customer_id), "live_copies": live,
            "live_total": sum(live.values()), "raw_bytes_on_disk": raw, "raw_total": sum(raw.values())}


# ---- self-check: our own outputs must not leak ----------------------------------------------
SELF_SCAN_EXCLUDE = {".venv", ".git", "data", "__pycache__"}  # data/ holds the stores + canary fixture


def own_output_files() -> list:
    """runs/*, RUN_NOTES.md, and every *.log file in the repo."""
    files = [p for p in config.RUNS_DIR.rglob("*") if p.is_file()] if config.RUNS_DIR.exists() else []
    notes = config.ROOT / "RUN_NOTES.md"
    if notes.exists():
        files.append(notes)
    for p in config.ROOT.rglob("*.log"):
        if not SELF_SCAN_EXCLUDE.intersection(p.relative_to(config.ROOT).parts) and p not in files:
            files.append(p)
    return files


def scan_own_outputs() -> dict:
    """Scan our own outputs for ANY customer's canary tokens or name. Reports counts only."""
    fixture = json.loads(config.CANARIES_PATH.read_text())
    needles = [t for c in fixture.values() for t in c["tokens"] + [c["name"]] + c.get("pii", [])]
    hits = {}
    files = own_output_files()
    for p in files:
        n = sum(_raw_hits([str(p)], t) for t in needles)
        if n:
            hits[str(p.relative_to(config.ROOT))] = n
    return {"files_scanned": len(files), "needles": len(needles), "files_with_hits": hits,
            "total_hits": sum(hits.values())}
