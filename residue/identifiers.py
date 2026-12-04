"""Normalized identifier matching shared by the Write Hook, the Verifier, the rebuild leak check and the audit.

- Phone: digits only, compare the last 10 digits. Separators between digits (space, '-', '.', '(', ')') are
  removed first, so "+1-555-123-4567", "555 123 4567", "(555) 123-4567" and "5551234567" all match.
- Email: lowercase, all whitespace removed ("Jane @ Example.com" matches "jane@example.com").
- Title + last name: "Mr./Ms./Mrs./Dr. <last name>" (dot optional, any case). This is only a CANDIDATE: several
  customers can share a last name and the title can refer to someone else, so callers resolve it with
  residue.judge (an LLM disambiguation step) before tagging or counting it.
"""
import re

TITLES = ("mr", "ms", "mrs", "dr")
_TITLE_RE = re.compile(r"(?<!\w)(?:" + "|".join(TITLES) + r")\.?\s+([A-Za-z][\w'’-]*)", re.I)


def digits10(phone: str | None) -> str:
    d = re.sub(r"\D", "", phone or "")
    return d[-10:] if len(d) >= 10 else ""


def collapse_digits(text: str) -> str:
    """Remove separators that sit between two digits, so digit groups become one run."""
    return re.sub(r"(?<=\d)[\s\-.()]+(?=\d)", "", text or "")


def phone_in(text: str, phone: str | None) -> bool:
    d = digits10(phone)
    return bool(d) and d in collapse_digits(text)


def compact_email_text(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def email_in(text: str, email: str | None) -> bool:
    e = compact_email_text(email or "")
    return bool(e) and e in compact_email_text(text)


def last_name(name: str | None) -> str:
    toks = [t for t in re.split(r"\s+", (name or "").strip()) if t]
    return toks[-1] if len(toks) >= 2 else ""


def title_mentions(text: str) -> list[str]:
    """Surnames that follow a title in the text (lowercased, possessive "'s" stripped)."""
    out = []
    for m in _TITLE_RE.finditer(text or ""):
        w = re.sub(r"['’]s$", "", m.group(1)).lower()
        out.append(w)
    return out


def title_last_in(text: str, name: str | None) -> bool:
    ln = last_name(name).lower()
    return bool(ln) and ln in title_mentions(text)
