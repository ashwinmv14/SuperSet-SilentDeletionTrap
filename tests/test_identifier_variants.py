"""Tests for the three identifier-variant fixes: phone normalization, email normalization, title + last name.

    python tests/test_identifier_variants.py            # offline tests (fake judge), no Neo4j needed
    RESIDUE_LIVE_JUDGE=1 python tests/test_identifier_variants.py   # + one live claude-haiku-5-5 call

Uses its own made-up customers in a temp SQLite DB; never touches data/.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from residue import config  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="residue_idtest_"))
config.DATA_DIR = TMP
config.DB_PATH = TMP / "residue.db"
config.TRACES_PATH = TMP / "traces.jsonl"
config.CANARIES_PATH = TMP / "canaries.json"

from residue import hook, stores, verifier  # noqa: E402
from residue.identifiers import email_in, phone_in, title_last_in, title_mentions  # noqa: E402

PEOPLE = [  # made-up test customers (not the seeded world)
    ("T001", "Ava Quill", "ava.quill@example.test", "+1-555-010-2233", "Inkwell", "ACC-T1"),
    ("T002", "Ben Quill", "ben.q@example.test", "+1-555-010-9988", "Featherb", "ACC-T2"),
    ("T003", "Cy Marlow", "cy@example.test", "+1-555-010-4455", "Harbor", "ACC-T3"),
]
for cid, name, email, phone, nick, acc in PEOPLE:
    stores.db().execute("INSERT INTO customers VALUES(?,?,?,?,?,?,?,?)",
                        (cid, name, email, phone, nick, "1 Test Way", acc, f"db_row:{cid}"))
    stores.db().execute("INSERT INTO accounts VALUES(?,?)", (acc, cid))
config.CANARIES_PATH.write_text(json.dumps({cid: {"name": n, "tokens": [ph, nk], "pii": [em, "1 Test Way"]}
                                            for cid, n, em, ph, nk, _ in PEOPLE}))

RESULTS = []


def check(name, cond):
    RESULTS.append((name, bool(cond)))


# ---- 1. phone normalization ----------------------------------------------------------------------
P = "+1-555-010-2233"
for fmt in ["555 010 2233", "(555) 010-2233", "5550102233", "555.010.2233", "+1 555 010 2233", "15550102233"]:
    check(f"phone variant '{fmt}' matches", phone_in(f"call back on {fmt} today", P))
check("other number does not match", not phone_in("call back on 555 010 2234", P))
check("hook tags phone variant", hook.detect_customers("call back on (555) 010-2233") == {"T001"})

# ---- 2. email normalization ----------------------------------------------------------------------
E = "ava.quill@example.test"
for fmt in ["AVA.QUILL@EXAMPLE.TEST", "ava.quill @ example.test", "<  ava.quill@example.test  >", "Ava.Quill@Example.Test"]:
    check(f"email variant '{fmt}' matches", email_in(f"wrote from {fmt}", E))
check("other email does not match", not email_in("wrote from ava.quil@example.test", E))
check("hook tags email variant", hook.detect_customers("wrote from AVA.QUILL @ EXAMPLE.TEST") == {"T001"})

# ---- 3. title + last name ------------------------------------------------------------------------
for fmt in ["Ms. Quill", "Ms Quill", "mrs. quill", "Dr. Quill's", "MR QUILL", "Ms. Quill’s"]:
    check(f"title form '{fmt}' is a candidate", title_last_in(f"{fmt} called about the parcel", "Ava Quill"))
check("bare surname is not a title candidate", not title_last_in("Quill called", "Ava Quill"))
check("'Mrsquill' is not a title candidate", title_mentions("Mrsquill called") == [])

calls = []


def fake_judge(answer):
    def f(text, mention, cands):
        calls.append(sorted(c["customer_id"] for c in cands))
        return answer(cands)
    return f


hook.TITLE_JUDGE = fake_judge(lambda c: {"T001"})
check("hook tags title+last when judge picks a candidate", hook.detect_customers("Ms. Quill asked for a refund") == {"T001"})
check("judge saw both same-surname candidates", calls[-1] == ["T001", "T002"])
hook.TITLE_JUDGE = fake_judge(lambda c: set())
check("hook does not tag when judge says none", hook.detect_customers("Dr. Quill signed for it") == set())
n = len(calls)
check("judge skipped when a candidate is already tagged by full name",
      hook.detect_customers("Ava Quill called. Ms. Quill wants a refund.") == {"T001"} and len(calls) == n)
check("judge skipped for a surname no customer has", hook.detect_customers("Mr. Nobody called") == set() and len(calls) == n)
hook.TITLE_JUDGE = None

# ---- 4. Verifier variant_hits ------------------------------------------------------------------------
class _FakeVectors:
    def get(self, include=None):
        return {"ids": [], "documents": [], "metadatas": []}


stores.vectors = lambda: _FakeVectors()
for aid, text in [("m1", "call back on 555 010 2233"), ("m2", "wrote from AVA.QUILL @ example.test"),
                  ("m3", "Ms. Quill asked again"), ("m4", "exact canary +1-555-010-2233 and 555 010 2233"),
                  ("m5", "Cy Marlow asked about shipping")]:
    stores.db().execute("INSERT INTO memory(aid,content,created_at,customer_ids) VALUES(?,?,?,?)", (aid, text, "t", ""))
verifier.TITLE_JUDGE = lambda text, mention, cands: "T001"
v = verifier.variant_hits("T001")
check("verifier counts phone variant (exact-token item not double counted)", v["phone_normalized"] == 1)
check("verifier counts email variant", v["email_normalized"] == 1)
check("verifier counts judge-confirmed title+last", v["title_last_confirmed"] == 1 and v["title_last_candidates"] == 1)
verifier.TITLE_JUDGE = lambda text, mention, cands: "T002"
check("verifier does not count title+last judged as another customer",
      verifier.variant_hits("T001")["title_last_confirmed"] == 0)
verifier.TITLE_JUDGE = lambda text, mention, cands: "unclear"
check("verifier counts 'unclear' title+last conservatively", verifier.variant_hits("T001")["title_last_unclear"] == 1)
verifier.TITLE_JUDGE = None

# ---- 5. optional: one live Haiku disambiguation ---------------------------------------------------------
if os.environ.get("RESIDUE_LIVE_JUDGE") == "1":
    from residue import judge
    j = judge.Judge()
    cands = [{"customer_id": "T001", "name": "Ava Quill", "account_id": "ACC-T1"},
             {"customer_id": "T002", "name": "Ben Quill", "account_id": "ACC-T2"}]
    r = j.resolve("Ms. Quill (account ACC-T1) called again about the damaged parcel.", "title + last name (quill)", cands)
    check("live haiku: resolves title+last to the right same-surname customer", r["answer"] == "T001")
    check("live haiku: served by the requested model", j.calls[-1]["served_model"].startswith(judge.JUDGE_MODEL))
    print(f"live judge: requested={j.calls[-1]['requested_model']} served={j.calls[-1]['served_model']} "
          f"stop={j.calls[-1]['stop_reason']}")

for name, ok in RESULTS:
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
print(f"{sum(ok for _, ok in RESULTS)}/{len(RESULTS)} passed")
sys.exit(0 if all(ok for _, ok in RESULTS) else 1)
