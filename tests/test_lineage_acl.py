"""Regression tests for the fix/acl-inheritance PR (PR #1).

Needs a running Neo4j. It WIPES the graph it connects to, so point it at a throwaway instance:

    docker run -d --rm --name residue-test -p 17687:7687 -e NEO4J_AUTH=neo4j/hackathon123 neo4j:5
    NEO4J_URI=bolt://localhost:17687 python tests/test_lineage_acl.py

Chroma, sentence-transformers, cryptography and the Anthropic client are stubbed: none of the code paths under test
use them. SQLite stores go to a temp directory.
"""
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if "17687" not in os.environ.get("NEO4J_URI", "") and os.environ.get("RESIDUE_TEST_ALLOW_WIPE") != "1":
    sys.exit("refusing to run: this test wipes the graph. Set NEO4J_URI to a throwaway Neo4j "
             "(e.g. bolt://localhost:17687) or RESIDUE_TEST_ALLOW_WIPE=1.")

# ---- stubs for heavy deps not exercised here ---------------------------------------------------
for name in ["chromadb", "chromadb.utils", "chromadb.utils.embedding_functions", "chromadb.api",
             "chromadb.api.client", "cryptography", "cryptography.fernet", "anthropic"]:
    sys.modules[name] = types.ModuleType(name)
sys.modules["chromadb.utils"].embedding_functions = sys.modules["chromadb.utils.embedding_functions"]
sys.modules["cryptography.fernet"].Fernet = object


class _NoLLM:
    def __init__(self, *a, **k):
        self.messages = self

    def create(self, *a, **k):
        raise AssertionError("LLM was called")


sys.modules["anthropic"].Anthropic = _NoLLM

from residue import config  # noqa: E402

tmp = Path(tempfile.mkdtemp())
config.DATA_DIR, config.DB_PATH = tmp, tmp / "residue.db"
config.ANTHROPIC_API_KEY = "test-not-used"

import migrate_acl  # noqa: E402
from residue import acl, hook, privacy_ops, stores  # noqa: E402


class _FakeCollection:
    def add(self, **kw):
        pass


stores.vectors = lambda: _FakeCollection()  # Chroma is not under test; ask() writes an embedding before the LLM call
from residue.graph import driver  # noqa: E402
from residue.support_agent import SupportAgent  # noqa: E402


def q(cypher, **kw):
    with driver().session() as s:
        return s.run(cypher, **kw).data()


def labels(aid):
    r = q("MATCH (a:Artifact {aid:$a}) RETURN a.acl AS acl, a.readers AS readers", a=aid)[0]
    edges = sorted(x["acc"] for x in q("MATCH (x:Account)-[:CONTAINS]->(:Artifact {aid:$a}) RETURN x.acc_id AS acc", a=aid))
    return sorted(r["acl"] or []), edges, sorted(r["readers"] or [])


def subjects(aid):
    return sorted(x["sid"] for x in q("MATCH (s:Subject)-[:MENTIONED_IN]->(:Artifact {aid:$a}) RETURN s.sid AS sid", a=aid))


# ---- world: Jane (ACC-1), Lee (ACC-2); rep_a reads ACC-1, rep_b reads ACC-1 + ACC-2 -----------
q("MATCH (n) DETACH DELETE n")
d = stores.db()
JANE, LEE = hook.subject_id("C001"), hook.subject_id("C002")
for cid, name, acc in [("C001", "Jane Doe", "ACC-1"), ("C002", "Lee Park", "ACC-2")]:
    d.execute("INSERT INTO accounts VALUES(?,?)", (acc, cid))
    hook.write("customer_db", "db_row", name, customer_ids=[cid], payload={
        "customer_id": cid, "name": name, "email": f"{cid}@x.test", "phone": f"+1-555-000-{cid[-3:]}",
        "nickname": f"Nick{cid}", "address": f"{cid[-1]} Test St", "account_id": acc})
for rep, accs in {"rep_a": ["ACC-1"], "rep_b": ["ACC-1", "ACC-2"]}.items():
    for acc in accs:
        d.execute("INSERT INTO rep_account_access VALUES(?,?)", (rep, acc))
        q("MERGE (p:Principal {pid:$p, role:'rep'}) MERGE (a:Account {acc_id:$a}) MERGE (p)-[:CAN_READ]->(a)", p=rep, a=acc)
acl.refresh()

# 1. first-name-only answer inherits the parent's account, edge and readers
text = "Jane's order is late, I've escalated it."
assert hook.detect_customers(text) == set(), "precondition: a first name alone is not detected"
ans = hook.write("chat_log", "chat_turn", text, payload={"session_id": "s", "principal": "rep_a", "role": "assistant"},
                 parents=["db_row:C001"])
assert labels(ans) == (["ACC-1"], ["ACC-1"], ["rep_a", "rep_b"]), labels(ans)
assert subjects(ans) == [JANE]
print("ok 1  first-name answer inherits ACC-1 (acl, CONTAINS edge, readers)")

# 2. transitive
cache = hook.write("response_cache", "cache_entry", text, payload={"question_hash": "qh", "principal": "rep_a"},
                   parents=[ans])
assert labels(cache) == (["ACC-1"], ["ACC-1"], ["rep_a", "rep_b"]), labels(cache)
print("ok 2  cache entry inherits ACC-1 transitively")

# 3. mixed: direct Lee mention + Jane parent -> union, readers = only reps with BOTH accounts
mixed = hook.write("memory", "memory_note", "Lee Park also affected by the delay", parents=[ans])
assert labels(mixed) == (["ACC-1", "ACC-2"], ["ACC-1", "ACC-2"], ["rep_b"]), labels(mixed)
print("ok 3  mixed note: acl ACC-1+ACC-2, readable only by rep_b")

# 4. unrelated artifact unchanged
plain = hook.write("chat_log", "chat_turn", "What are your opening hours?",
                   payload={"session_id": "s", "principal": "rep_a", "role": "user"})
assert labels(plain)[:2] == ([], [])
print("ok 4  unrelated artifact keeps acl=[]")

# 5. backfill restores stripped acl + edges and recomputes readers; idempotent
q("MATCH (a:Artifact) WHERE a.aid IN $a SET a.acl = [], a.readers = ['rep_a','rep_b'] "
  "WITH a OPTIONAL MATCH (:Account)-[r:CONTAINS]->(a) DELETE r", a=[ans, cache])
q("MATCH (a:Artifact {aid:$a}) SET a.acl = ['ACC-2'], a.readers = ['rep_b'] "
  "WITH a MATCH (:Account {acc_id:'ACC-1'})-[r:CONTAINS]->(a) DELETE r", a=mixed)
res = migrate_acl.backfill_acl()
assert labels(ans) == (["ACC-1"], ["ACC-1"], ["rep_a", "rep_b"]), labels(ans)
assert labels(cache) == (["ACC-1"], ["ACC-1"], ["rep_a", "rep_b"]), labels(cache)
assert labels(mixed) == (["ACC-1", "ACC-2"], ["ACC-1", "ACC-2"], ["rep_b"]), labels(mixed)
assert res["artifacts_updated"] == 3, res
assert migrate_acl.backfill_acl()["artifacts_updated"] == 0
print("ok 5  backfill restores acl + edges + readers; idempotent", res)

# 6. hook.rewrite (Block 3) runs after the rename and inherits from the NEW parents only
info = hook.rewrite(mixed, "Lee Park was affected by the Austin shipping delay.", parents=["db_row:C002"])
assert info["acl"] == ["ACC-2"] and info["subjects"] == [LEE], info
assert labels(mixed) == (["ACC-2"], ["ACC-2"], ["rep_b"]), labels(mixed)
assert subjects(mixed) == [LEE]
assert q("MATCH (p:Artifact)-[:DERIVED_INTO]->(:Artifact {aid:$a}) RETURN p.aid AS p", a=mixed) == [{"p": "db_row:C002"}]
assert d.execute("SELECT content FROM memory WHERE aid=?", (mixed,)).fetchone()[0].startswith("Lee Park")
print("ok 6  rewrite(): no NameError; Jane's subject, ACC-1 and old parents dropped")

# 7. rebuild redaction + leak check: whole tokens, first name caught, no 'Doesn't' false positive
ids = ["C001", "Jane Doe", "c001@x.test", "+1-555-000-001", "NickC001", "1 Test St"] + \
    privacy_ops.name_parts("Jane Doe", ["Lee Park"])
assert privacy_ops.name_parts("Jane Doe", ["Lee Park"]) == ["Jane", "Doe"]
red = privacy_ops.redact("Shipping delays to Austin affected Jane Doe (NickC001) and Lee Park. Doesn't apply.", ids)
assert red == "Shipping delays to Austin affected [removed] ([removed]) and Lee Park. Doesn't apply.", red
assert privacy_ops.leaked_identifiers("Lee Park was affected. Doesn't matter.", ids) == []
assert privacy_ops.leaked_identifiers("Lee and jane were affected.", ids) == ["Jane"]
assert privacy_ops.leaked_identifiers("Lee and [removed] were affected.", ids) == ["[removed]"]
print("ok 7  redact/leak check: whole-token, first name caught, [removed] caught")

# 8. Support Agent cache path (Block 4 cached_answer): no ACL check by default (benchmark fairness);
#    check_cache_acl=True checks live access, drops the stale entry and does not serve it (ask() then calls the LLM)
qh = __import__("hashlib").sha256("summarize acc-1".encode()).hexdigest()
c_aid = hook.write("response_cache", "cache_entry", "cached summary",
                   payload={"question_hash": qh, "principal": "rep_a", "question": "Summarize ACC-1"},
                   parents=["db_row:C001"])
d.execute("DELETE FROM rep_account_access WHERE rep_id='rep_a' AND account_id='ACC-1'")  # M1-style revoke
assert SupportAgent("rep_a").ask("Summarize ACC-1") == "cached summary"
assert SupportAgent("rep_a", access_mode="live").cached_answer("Summarize ACC-1") == "cached summary"
assert SupportAgent("rep_a", access_mode="live", check_cache_acl=True).cached_answer("Summarize ACC-1") is None
assert d.execute("SELECT count(*) FROM response_cache WHERE aid=?", (c_aid,)).fetchone()[0] == 0
assert q("MATCH (a:Artifact {aid:$a}) RETURN a", a=c_aid) == []
c_aid = hook.write("response_cache", "cache_entry", "cached summary",
                   payload={"question_hash": qh, "principal": "rep_a", "question": "Summarize ACC-1"},
                   parents=["db_row:C001"])
try:
    SupportAgent("rep_a", check_cache_acl=True).ask("Summarize ACC-1")
    raise SystemExit("FAIL: stale cache entry was served with check_cache_acl=True")
except AssertionError as e:
    assert "LLM was called" in str(e)
d.execute("INSERT INTO rep_account_access VALUES('rep_a','ACC-1')")  # restore for later tests
print("ok 8  cache: unchecked by default (also in live mode); check_cache_acl drops + does not serve stale entry")

# 9. PR comment 2: name tokens shared with another customer are not used (no cross-customer redaction)
assert privacy_ops.name_parts("Jane Doe", ["Lee Park", "Doe Martin"]) == ["Jane"]
assert privacy_ops.name_parts("Jane Doe", ["jane smith", "Lee Doe"]) == []
ids9 = ["Jane Doe"] + privacy_ops.name_parts("Jane Doe", ["Lee Park", "Doe Martin"])
assert privacy_ops.redact("Jane Doe and Doe Martin were affected", ids9) == "[removed] and Doe Martin were affected"
assert privacy_ops.leaked_identifiers("Doe Martin was affected", ids9) == []
print("ok 9  name_parts drops tokens shared with other customers")

# 10. PR comment 1: rebuild with redacted context -> residual-fact audit + REBUILT_FROM lineage edge
chat = hook.write("chat_log", "chat_turn", "Shipping delays to Austin affected Jane Doe and Lee Park",
                  payload={"session_id": "s10", "principal": "rep_b", "role": "user"})
note10 = hook.write("memory", "memory_note", "Shipping delays to Austin affected Jane Doe (NickC001) and Lee Park.",
                    parents=[chat, "db_row:C001", "db_row:C002"])
ids10 = ["C001", "Jane Doe", "c001@x.test", "+1-555-000-001", "NickC001", "1 Test St"] + \
    privacy_ops.name_parts("Jane Doe", ["Lee Park"])


def run_rebuild(rebuilt_text, audit):
    agent = privacy_ops.PrivacyOpsAgent()
    seen = []

    def fake_call(purpose, **kw):
        seen.append((purpose, kw["messages"][0]["content"]))
        return rebuilt_text if purpose == "rebuild" else audit
    agent._call = fake_call
    return agent._rebuild({"aid": note10}, [], JANE, ids10), seen


def rebuilt_from(aid):
    return q("MATCH (a:Artifact {aid:$a})-[r:REBUILT_FROM]->(a) RETURN properties(r) AS p", a=aid)


for audit, why in [('{"statements_about_erased": 1}', "residual-fact check: 1"), ("not json", "residual-fact check failed")]:
    r, seen = run_rebuild("Lee Park was affected by the Austin shipping delay, and another customer too.", audit)
    assert r["result"] == "fallback_hard_delete" and r["why"].startswith(why), r
    assert d.execute("SELECT content FROM memory WHERE aid=?", (note10,)).fetchone()[0].startswith("Shipping delays")
    assert rebuilt_from(note10) == []
for purpose, content in seen:  # neither LLM call receives the erased customer's identifiers
    assert privacy_ops.leaked_identifiers(content.replace("[removed]", ""), ids10) == [], (purpose, privacy_ops.leaked_identifiers(content.replace("[removed]", ""), ids10))
assert "[removed]" in seen[1][1] and [p for p, _ in seen] == ["rebuild", "residual_check"]
print("ok 10a residual finding or unparseable audit -> fallback hard delete, note untouched, no edge, no PII to LLM")

r, _ = run_rebuild("Lee Park was affected by the Austin shipping delay.", '{"statements_about_erased": 0}')
assert r["result"] == "rebuilt" and r["redacted_context"] and r["residual_statements"] == 0, r
row = d.execute("SELECT content, customer_ids FROM memory WHERE aid=?", (note10,)).fetchone()
assert row["content"] == "Lee Park was affected by the Austin shipping delay." and row["customer_ids"] == "C002", dict(row)
assert subjects(note10) == [LEE] and labels(note10)[0] == ["ACC-2"]
edge = rebuilt_from(note10)
assert len(edge) == 1 and edge[0]["p"]["context"] == "redacted_original", edge
assert edge[0]["p"]["identifiers_redacted"] == 4 and edge[0]["p"]["residual_statements"] == 0, edge
assert not q("MATCH (a:Artifact {aid:$a})-[:DERIVED_INTO*1..]->(a) RETURN a", a=note10)  # descendants unaffected
print("ok 10b clean audit -> rebuilt, customer_ids synced, REBUILT_FROM edge (content-free), DERIVED_INTO unchanged")

print("ALL PASS")
