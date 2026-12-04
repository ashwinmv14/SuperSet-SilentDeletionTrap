"""Per-subject Fernet data keys (for crypto-shredding of append-only traces)."""
from datetime import datetime, timezone

from cryptography.fernet import Fernet

from residue import stores


def get(sid: str) -> bytes | None:
    r = stores.db().execute("SELECT key FROM subject_keys WHERE sid=?", (sid,)).fetchone()
    return r[0] if r else None


def get_or_create(sid: str) -> bytes:
    k = get(sid)
    if k is None:
        k = Fernet.generate_key()
        stores.db().execute("INSERT INTO subject_keys VALUES(?,?,?)",
                            (sid, k, datetime.now(timezone.utc).isoformat()))
    return k


def destroy(sid: str) -> bool:
    return stores.db().execute("DELETE FROM subject_keys WHERE sid=?", (sid,)).rowcount > 0


def encrypt(text: str, sids) -> str:
    """Nested encryption under every mentioned subject's key: destroying any one key makes it unreadable."""
    tok = text.encode()
    for sid in sorted(sids):
        tok = Fernet(get_or_create(sid)).encrypt(tok)
    return tok.decode()


def decrypt(ct: str, sids) -> str | None:
    """Returns plaintext, or None if any required key has been destroyed."""
    tok = ct.encode()
    for sid in sorted(sids, reverse=True):
        k = get(sid)
        if k is None:
            return None
        tok = Fernet(k).decrypt(tok)
    return tok.decode()
