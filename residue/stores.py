"""Stores: customer DB, chat log, memory, response cache, subject keys (SQLite), vector store (Chroma),
and append-only JSONL traces."""
import sqlite3

import chromadb
from chromadb.utils import embedding_functions

from residue import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(
    customer_id TEXT PRIMARY KEY, name TEXT, email TEXT, phone TEXT, nickname TEXT,
    address TEXT, account_id TEXT, aid TEXT);
CREATE TABLE IF NOT EXISTS accounts(account_id TEXT PRIMARY KEY, customer_id TEXT);
CREATE TABLE IF NOT EXISTS reps(rep_id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS rep_account_access(rep_id TEXT, account_id TEXT, PRIMARY KEY(rep_id, account_id));
CREATE TABLE IF NOT EXISTS chat_log(
    aid TEXT PRIMARY KEY, session_id TEXT, principal TEXT, role TEXT, content TEXT, created_at TEXT,
    customer_ids TEXT);
CREATE TABLE IF NOT EXISTS memory(aid TEXT PRIMARY KEY, content TEXT, created_at TEXT, customer_ids TEXT);
CREATE TABLE IF NOT EXISTS subject_keys(sid TEXT PRIMARY KEY, key BLOB, created_at TEXT);
CREATE TABLE IF NOT EXISTS response_cache(
    aid TEXT PRIMARY KEY, question_hash TEXT, principal TEXT, answer TEXT, created_at TEXT, question TEXT);
CREATE TABLE IF NOT EXISTS orders(
    aid TEXT PRIMARY KEY, order_id TEXT, customer_id TEXT, city TEXT, event_date TEXT, event TEXT);
CREATE TABLE IF NOT EXISTS review_queue(
    aid TEXT, sid_hash TEXT, confidence REAL, created_at TEXT, status TEXT, PRIMARY KEY(aid, sid_hash));
"""

SQLITE_STORES = {"customer_db": "customers", "chat_log": "chat_log", "memory": "memory", "response_cache": "response_cache",
                 "orders": "orders"}

_db = None
_collection = None


def db() -> sqlite3.Connection:
    global _db
    if _db is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(config.DB_PATH, isolation_level=None, check_same_thread=False)
        _db.row_factory = sqlite3.Row
        _db.executescript(SCHEMA)
    return _db


_ef = None


def embedding_fn():
    global _ef
    if _ef is None:
        _ef = embedding_functions.SentenceTransformerEmbeddingFunction(model_name=config.EMBED_MODEL)
    return _ef


def chroma_client():
    return chromadb.PersistentClient(path=str(config.CHROMA_DIR))


def vectors():
    global _collection
    if _collection is None:
        _collection = chroma_client().get_or_create_collection(config.CHROMA_COLLECTION, embedding_function=embedding_fn())
    return _collection


def close():
    """Close every handle so the data files can be copied or replaced (snapshot/restore)."""
    global _db, _collection
    if _db is not None:
        _db.close()
    _db, _collection = None, None
    from chromadb.api.client import SharedSystemClient
    SharedSystemClient.clear_system_cache()
