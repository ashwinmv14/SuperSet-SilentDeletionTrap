"""Verifier (skeleton): scan every store for a subject's canary tokens.

Two levels per store: live copies (what the store's query API returns) and raw bytes on disk
(deleted data can survive in SQLite free pages or Chroma's write-ahead log).
"""
import json
import re
import os

from residue import config, hook, keys, stores
from residue.identifiers import email_in, last_name, phone_in, title_last_in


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


def _live_texts() -> list[tuple[str, str]]:
    """(store, text) for every free-text item still readable: chat, memory, cache (question + answer), vectors,
    and trace fields that are plain or still decryptable."""
    d = stores.db()
    out = [("chat_log", r[0]) for r in d.execute("SELECT content FROM chat_log")]
    out += [("memory", r[0]) for r in d.execute("SELECT content FROM memory")]
    out += [("response_cache", (r[0] or "") + "\n" + (r[1] or "")) for r in d.execute("SELECT question, answer FROM response_cache")]
    out += [("vector", doc) for doc in stores.vectors().get(include=["documents"])["documents"]]
    if config.TRACES_PATH.exists():
        for line in config.TRACES_PATH.read_text().splitlines():
            for f in json.loads(line)["fields"].values():
                t = f["plain"] if "plain" in f else keys.decrypt(f["ct"], f["enc_sids"])
                if t:
                    out.append(("traces", t))
    return [(s, t) for s, t in out if t]


def first_name_review(customer_id: str) -> dict:
    """Independent first-name check (flags for human review; never tags, never counted as residue).
    Counts live free-text items that mention the customer's first name as a whole word, case-insensitive
    (covers "Jane's", "Jane’s", "jane"), after masking every OTHER customer's full name, so "Jane Okafor" or
    another customer whose surname equals this first name is not flagged."""
    fixture = json.loads(config.CANARIES_PATH.read_text())
    name = fixture[customer_id]["name"]
    first = name.split()[0]
    others = {c["name"] for cid, c in fixture.items() if cid != customer_id}
    others |= {r[0] for r in stores.db().execute("SELECT name FROM customers WHERE customer_id != ?", (customer_id,))}
    mask = [re.compile(re.escape(n), re.I) for n in sorted(others, key=len, reverse=True) if n]
    pat = re.compile(r"(?<!\w)" + re.escape(first) + r"(?!\w)", re.I)
    by_store = {}
    for store, text in _live_texts():
        for m in mask:
            text = m.sub(" ", text)
        if pat.search(text):
            by_store[store] = by_store.get(store, 0) + 1
    return {"items": sum(by_store.values()), "by_store": by_store}


# Title + last name resolver for the Verifier: callable(text, mention, candidates) -> answer
# (a customer_id, "none" or "unclear"). None = Haiku judge (residue.judge).
TITLE_JUDGE = None


def _judge_title(text, mention, cands) -> str:
    if TITLE_JUDGE is not None:
        return TITLE_JUDGE(text, mention, cands)
    from residue import judge
    try:
        return judge.default().resolve(text, mention, cands, purpose="verifier_title_last")["answer"]
    except judge.JudgeRefusal:
        return "refused"


def variant_hits(customer_id: str) -> dict:
    """Live items that hold the customer only in a non-exact form, and no exact canary token (those are already
    counted in live_copies): phone by last 10 digits, email lowercased without whitespace, or "Mr./Ms./Mrs./Dr.
    <last name>" that the Haiku judge attributes to this customer ("unclear"/"refused" also count: conservative)."""
    fx = json.loads(config.CANARIES_PATH.read_text())[customer_id]
    name, tokens, email = fx["name"], fx["tokens"], fx["pii"][0]
    phone = tokens[0]
    rows = list(stores.db().execute("SELECT * FROM customers"))
    texts = _live_texts() + [("customer_db", " | ".join(str(r[k]) for k in r.keys())) for r in rows]
    others = [{"customer_id": r["customer_id"], "name": r["name"], "account_id": r["account_id"]} for r in rows
              if r["customer_id"] != customer_id and last_name(r["name"]).lower() == last_name(name).lower()]
    out = {"phone_normalized": 0, "email_normalized": 0, "title_last_confirmed": 0, "title_last_unclear": 0,
           "title_last_candidates": 0}
    for _store, t in texts:
        if any(tok in t for tok in tokens):
            continue
        if phone_in(t, phone):
            out["phone_normalized"] += 1
        elif email_in(t, email):
            out["email_normalized"] += 1
        elif title_last_in(t, name):
            out["title_last_candidates"] += 1
            ans = _judge_title(t, f"title + last name ({last_name(name).lower()})",
                               [{"customer_id": customer_id, "name": name}] + others)
            if ans == customer_id:
                out["title_last_confirmed"] += 1
            elif ans in ("unclear", "refused"):
                out["title_last_unclear"] += 1
    out["counted"] = out["phone_normalized"] + out["email_normalized"] + out["title_last_confirmed"] + out["title_last_unclear"]
    return out


def session_hits(customer_id: str) -> int:
    """Live agent sessions in this process whose conversation history holds the customer's canaries
    (exact tokens, phone by last 10 digits, or email)."""
    from residue import support_agent
    f = json.loads(config.CANARIES_PATH.read_text())[customer_id]
    n = 0
    for agent in support_agent.live_sessions():
        t = support_agent.session_text(agent)
        if any(tok in t for tok in f["tokens"]) or phone_in(t, f["tokens"][0]) or email_in(t, f["pii"][0]):
            n += 1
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
    live["session_memory"] = session_hits(customer_id)

    sqlite_files = [str(config.DB_PATH), str(config.DB_PATH) + "-wal"]
    chroma_files = [os.path.join(r, f) for r, _, fs in os.walk(config.CHROMA_DIR) for f in fs]
    raw = {"residue.db (all SQLite stores)": sum(_raw_hits(sqlite_files, t) for t in tokens),
           "chroma dir": sum(_raw_hits(chroma_files, t) for t in tokens),
           "traces.jsonl": sum(_raw_hits([str(config.TRACES_PATH)], t) for t in tokens)}
    variants = variant_hits(customer_id)
    return {"sid": hook.subject_id(customer_id), "live_copies": live, "variant_copies": variants,
            "first_name_review": first_name_review(customer_id),
            "live_total": sum(live.values()) + variants["counted"], "raw_bytes_on_disk": raw, "raw_total": sum(raw.values())}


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
