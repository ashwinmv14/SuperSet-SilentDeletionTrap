"""Signed receipts: Ed25519 signature over receipt_hash (= SHA-256 of the canonical receipt body).

Private key: data/receipt_signing_key.pem (gitignored; created on first use, mode 600).
Public key:  receipt_public_key.pem in the repo root (committed), so anyone can verify a receipt.
Receipts hold hashes, IDs and counts only.
"""
import base64
import hashlib
import json
import os

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from residue import config

PRIVATE_KEY_PATH = config.ROOT / "data" / "receipt_signing_key.pem"
PUBLIC_KEY_PATH = config.ROOT / "receipt_public_key.pem"
SIGNED_FIELDS_EXCLUDED = ("receipt_hash", "signature", "body_json")


def canonical(body: dict) -> str:
    return json.dumps({k: v for k, v in body.items() if k not in SIGNED_FIELDS_EXCLUDED}, sort_keys=True)


def _private_key() -> Ed25519PrivateKey:
    if not PRIVATE_KEY_PATH.exists():
        PRIVATE_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        key = Ed25519PrivateKey.generate()
        PRIVATE_KEY_PATH.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
        os.chmod(PRIVATE_KEY_PATH, 0o600)
        PUBLIC_KEY_PATH.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    return serialization.load_pem_private_key(PRIVATE_KEY_PATH.read_bytes(), password=None)


def public_key_pem() -> str:
    if not PUBLIC_KEY_PATH.exists():
        _private_key()
    return PUBLIC_KEY_PATH.read_text()


def public_key_fingerprint() -> str:
    return hashlib.sha256(public_key_pem().encode()).hexdigest()[:16]


def sign(receipt_hash: str) -> str:
    return base64.b64encode(_private_key().sign(receipt_hash.encode())).decode()


def verify_receipt(r: dict, public_pem: str | None = None) -> dict:
    """r: a receipt as returned by PrivacyOpsAgent (body + receipt_hash + signature) or a Receipt graph node
    (with body_json). Returns {"hash_ok", "signature_valid", "status"}."""
    if not r.get("signature"):
        return {"hash_ok": None, "signature_valid": False, "status": "unsigned (legacy receipt)"}
    body_json = r["body_json"] if r.get("body_json") else canonical(r)
    hash_ok = hashlib.sha256(body_json.encode()).hexdigest() == r.get("receipt_hash")
    pub: Ed25519PublicKey = serialization.load_pem_public_key((public_pem or public_key_pem()).encode())
    try:
        pub.verify(base64.b64decode(r["signature"]), r["receipt_hash"].encode())
        sig_ok = True
    except (InvalidSignature, ValueError):
        sig_ok = False
    status = "signature valid" if hash_ok and sig_ok else ("hash mismatch" if not hash_ok else "signature INVALID")
    return {"hash_ok": hash_ok, "signature_valid": hash_ok and sig_ok, "status": status}
