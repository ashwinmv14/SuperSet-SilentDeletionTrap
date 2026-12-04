"""Run output that cannot leak: every printed line, log line and run JSON passes a guard that
refuses to emit any synthetic customer's canary token, name, email or address.
Only counts, hashes, subject IDs (HMAC) and artifact IDs should ever be written."""
import hashlib
import json
from datetime import datetime, timezone

from residue import config


class LeakError(RuntimeError):
    pass


def h(text: str) -> str:
    """Short content hash for referring to a text without revealing it."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _needles() -> list[str]:
    if not config.CANARIES_PATH.exists():
        return []
    fixture = json.loads(config.CANARIES_PATH.read_text())
    return [n for c in fixture.values() for n in c["tokens"] + [c["name"]] + c.get("pii", [])]


class RunLog:
    def __init__(self, name: str):
        self.ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        self.log_path = config.RUNS_DIR / f"{name}_{self.ts}.log"
        self.json_path = config.RUNS_DIR / f"{name}_{self.ts}.json"

    def _guard(self, text: str):
        for i, n in enumerate(_needles()):  # re-read each time: the fixture is (re)created by seed()
            if n and n in text:
                raise LeakError(f"refusing to write output containing personal data (needle #{i})")

    def line(self, msg: str = ""):
        self._guard(msg)
        print(msg)
        with open(self.log_path, "a") as f:
            f.write(msg + "\n")

    def save(self, record: dict):
        text = json.dumps(record, indent=2, default=str)
        self._guard(text)
        self.json_path.write_text(text)
