"""One-time migration of the 'seeded' snapshot for Block 4 (no LLM calls, deterministic).

Adds the fields the M2 baseline relies on, filled exactly as the Write Hook now fills them at write time:
- chat_log.customer_ids, memory.customer_ids: customers detected in the text (ID, full name, phone, nickname, email)
- response_cache.question: the question text of the cache key (question, user), recovered from the user turn
"""
from residue import hook, snapshot, stores
from residue.graph import driver


def main():
    snapshot.restore("seeded")
    d = stores.db()
    for table, col in [("chat_log", "customer_ids"), ("memory", "customer_ids"), ("response_cache", "question")]:
        cols = [c[1] for c in d.execute(f"PRAGMA table_info({table})")]
        if col not in cols:
            d.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    for table in ["chat_log", "memory"]:
        for r in d.execute(f"SELECT aid, content FROM {table}").fetchall():
            d.execute(f"UPDATE {table} SET customer_ids=? WHERE aid=?",
                      (",".join(sorted(hook.detect_customers(r["content"]))), r["aid"]))
    filled = 0
    for r in d.execute("SELECT aid FROM response_cache").fetchall():
        with driver().session() as s:
            ups = [x["aid"] for x in s.run(
                "MATCH (u:Artifact {kind:'chat_turn'})-[:DERIVED_INTO]->(:Artifact {kind:'chat_turn'})"
                "-[:DERIVED_INTO]->(:Artifact {aid:$aid}) RETURN DISTINCT u.aid AS aid", aid=r["aid"])]
        q = [d.execute("SELECT content FROM chat_log WHERE aid=? AND role='user'", (u,)).fetchone() for u in ups]
        q = [x[0] for x in q if x]
        if len(q) == 1:
            d.execute("UPDATE response_cache SET question=? WHERE aid=?", (q[0], r["aid"]))
            filled += 1
    total = d.execute("SELECT count(*) FROM response_cache").fetchone()[0]
    tagged = {t: d.execute(f"SELECT count(*) FROM {t} WHERE customer_ids != ''").fetchone()[0] for t in ["chat_log", "memory"]}
    print(f"cache entries with question recovered: {filled}/{total}; rows with customer_ids: {tagged}")
    before = snapshot.world_digest()
    snapshot.save("seeded")
    snapshot.restore("seeded")
    print("re-saved snapshot restores exactly:", before == snapshot.world_digest())


if __name__ == "__main__":
    main()
