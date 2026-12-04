"""Central config. Secrets come from the environment (or a local .env), never from code."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "hackathon123")

# RESIDUE_WORLD_DIR: a separate working copy of the world (the UI uses data/ui_world); default is data/.
DATA_DIR = Path(os.environ["RESIDUE_WORLD_DIR"]).resolve() if os.environ.get("RESIDUE_WORLD_DIR") else ROOT / "data"
CHROMA_DIR = DATA_DIR / "chroma_data"
RUNS_DIR = ROOT / "runs"


def require_api_key() -> str:
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY is not set (export it or put it in .env)")
    return ANTHROPIC_API_KEY

DB_PATH = DATA_DIR / "residue.db"
CANARIES_PATH = DATA_DIR / "canaries.json"  # test fixture: synthetic canary tokens, used only by the Verifier
CHROMA_COLLECTION = "residue_vectors"
EMBED_MODEL = "all-MiniLM-L6-v2"

# Key for pseudonymous subject IDs (HMAC of customer_id). Dev default is fine for synthetic data.
SUBJECT_HMAC_KEY = os.environ.get("SUBJECT_HMAC_KEY", "residue-dev-hmac-key").encode()

SUPPORT_MODEL = "claude-sonnet-5-5"
TRACES_PATH = DATA_DIR / "traces.jsonl"       # append-only; personal fields encrypted per subject
SNAPSHOT_DIR = ROOT / "data" / "snapshots"   # snapshots are shared and only read by the UI
UI_LOCK = ROOT / "data" / "ui.lock"          # present (with a live PID) while the UI runs; benchmark.py refuses to run
