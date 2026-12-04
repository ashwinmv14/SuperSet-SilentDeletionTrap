"""Baseline methods (documented in BASELINES.md). None of them uses the lineage graph.

ERASE(customer_id)
  M1  delete the source row: customers row only.
  M2  per-store delete APIs (careful team, no lineage): delete by customer_id in every store that has the field
      (customers, chat_log.customer_ids, memory.customer_ids, Chroma metadata customer_ids), invalidate cache entries
      whose key (question text) contains the customer ID or full name, delete the accounts row, destroy the subject's
      trace key. Chroma deletes use the documented API (collection.delete); no physical purge.
REVOKE(principal, account)
  M1          update the access table only.
  M1 + live   same as M1; the Support Agent is run with access_mode="live" (recall checks the live table).
  M2          access table + remove the principal from stored reader lists on artifacts that directly carry the
              account ID (customer row with that account_id; chat/memory/vector text containing it) + invalidate
              cached answers whose cache key (question text) contains the account ID.
"""
import re

from residue import hook, keys, stores
from residue.graph import driver


def _has_id(field_value: str | None, cid: str) -> bool:
    return cid in (field_value or "").split(",")


# ---- ERASE -----------------------------------------------------------------------------------
def m1_erase(cid: str) -> dict:
    n = stores.db().execute("DELETE FROM customers WHERE customer_id=?", (cid,)).rowcount
    return {"customers": n}


def m2_erase(cid: str) -> dict:
    d = stores.db()
    row = d.execute("SELECT name FROM customers WHERE customer_id=?", (cid,)).fetchone()
    name = row["name"] if row else None
    out = {"customers": d.execute("DELETE FROM customers WHERE customer_id=?", (cid,)).rowcount,
           "accounts": d.execute("DELETE FROM accounts WHERE customer_id=?", (cid,)).rowcount}
    for table in ("chat_log", "memory"):
        aids = [r["aid"] for r in d.execute(f"SELECT aid, customer_ids FROM {table}") if _has_id(r["customer_ids"], cid)]
        for aid in aids:
            d.execute(f"DELETE FROM {table} WHERE aid=?", (aid,))
        out[table] = len(aids)
    col = stores.vectors()
    got = col.get(include=["metadatas"])
    vids = [i for i, m in zip(got["ids"], got["metadatas"]) if _has_id((m or {}).get("customer_ids"), cid)]
    if vids:
        col.delete(ids=vids)
    out["vector"] = len(vids)
    pats = [cid.lower()] + ([name.lower()] if name else [])
    cache = [r["aid"] for r in d.execute("SELECT aid, question FROM response_cache")
             if any(p in (r["question"] or "").lower() for p in pats)]
    for aid in cache:
        d.execute("DELETE FROM response_cache WHERE aid=?", (aid,))
    out["response_cache"] = len(cache)
    out["trace_key_destroyed"] = keys.destroy(hook.subject_id(cid))
    return out


# ---- REVOKE ----------------------------------------------------------------------------------
def m1_revoke(principal: str, account: str) -> dict:
    n = stores.db().execute("DELETE FROM rep_account_access WHERE rep_id=? AND account_id=?",
                            (principal, account)).rowcount
    return {"access_rows": n}


def m2_revoke(principal: str, account: str) -> dict:
    d = stores.db()
    out = m1_revoke(principal, account)
    pat = re.compile(r"(?<![\w-])" + re.escape(account) + r"(?![\w-]|\d)", re.I)
    direct = [r["aid"] for r in d.execute("SELECT aid FROM customers WHERE account_id=?", (account,))]
    for table, col in (("chat_log", "content"), ("memory", "content")):
        direct += [r["aid"] for r in d.execute(f"SELECT aid, {col} FROM {table}") if pat.search(r[col] or "")]
    got = stores.vectors().get(include=["documents"])
    direct += [i for i, doc in zip(got["ids"], got["documents"]) if pat.search(doc or "")]
    direct = sorted(set(direct))
    with driver().session() as s:
        s.run("UNWIND $aids AS aid MATCH (a:Artifact {aid:aid}) SET a.readers = [x IN a.readers WHERE x <> $p]",
              aids=direct, p=principal)
    out["relabelled_direct"] = len(direct)
    cache = [r["aid"] for r in d.execute("SELECT aid, question FROM response_cache") if pat.search(r["question"] or "")]
    for aid in cache:
        d.execute("DELETE FROM response_cache WHERE aid=?", (aid,))
    out["cache_invalidated"] = len(cache)
    return out
