"""Receipt signing tests (offline, no Neo4j): a signed receipt verifies; changing one byte anywhere fails.

    python tests/test_receipts.py
Uses a throwaway key pair in a temp directory (never the real data/ key).
"""
import base64
import hashlib
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from residue import receipts  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="residue_rcpt_"))
receipts.PRIVATE_KEY_PATH = tmp / "priv.pem"
receipts.PUBLIC_KEY_PATH = tmp / "pub.pem"

body = {"ticket_id": "T-1", "type": "ERASE", "subject_hash": "ab" * 32, "ts": "2026-12-04T00:00:00+00:00",
        "plan_hash": "cd" * 32, "action_counts": {"hard_delete": 3, "rebuild": 1}, "pending_human_review": [],
        "covered_stores": {"session_memory": {"sessions_cleared": 1}}, "principal": None, "account": None}
r = dict(body)
r["receipt_hash"] = hashlib.sha256(receipts.canonical(body).encode()).hexdigest()
r["signature"] = receipts.sign(r["receipt_hash"])
node = {"receipt_hash": r["receipt_hash"], "signature": r["signature"], "body_json": receipts.canonical(body)}

RESULTS = []


def check(name, cond):
    RESULTS.append((name, bool(cond)))


def flip(s: str, i: int) -> str:
    return s[:i] + chr(ord(s[i]) ^ 1) + s[i + 1:]


check("receipt dict verifies", receipts.verify_receipt(r)["status"] == "signature valid")
check("graph node form (body_json) verifies", receipts.verify_receipt(node)["status"] == "signature valid")
check("one byte changed in body_json -> fails", not receipts.verify_receipt({**node, "body_json": flip(node["body_json"], 10)})["signature_valid"])
check("one field changed in body -> fails", not receipts.verify_receipt({**r, "action_counts": {"hard_delete": 4, "rebuild": 1}})["signature_valid"])
check("one byte changed in receipt_hash -> fails", not receipts.verify_receipt({**r, "receipt_hash": flip(r["receipt_hash"], 0)})["signature_valid"])
sig = bytearray(base64.b64decode(r["signature"])); sig[0] ^= 1
check("one byte changed in signature -> fails", not receipts.verify_receipt({**r, "signature": base64.b64encode(bytes(sig)).decode()})["signature_valid"])
other = tmp / "other"; other.mkdir()
receipts.PRIVATE_KEY_PATH, receipts.PUBLIC_KEY_PATH = other / "priv.pem", other / "pub.pem"
check("wrong public key -> fails", not receipts.verify_receipt(r, public_pem=receipts.public_key_pem())["signature_valid"])
check("unsigned legacy receipt reported as unsigned", receipts.verify_receipt({"receipt_hash": "x"})["status"].startswith("unsigned"))

for name, ok in RESULTS:
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
print(f"{sum(ok for _, ok in RESULTS)}/{len(RESULTS)} passed")
sys.exit(0 if all(ok for _, ok in RESULTS) else 1)
