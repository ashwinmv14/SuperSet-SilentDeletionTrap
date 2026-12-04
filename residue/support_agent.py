"""Minimal Support Agent: manual Anthropic tool-use loop with lookup_customer, remember, recall.

Every write (chat turns, memory notes, embeddings, cache entries) goes through the Write Hook.
"""
import hashlib
import json
import re
import uuid
import weakref

import anthropic

from residue import acl, config, hook, stores
from residue.graph import driver
from residue.identifiers import email_in, phone_in

# Live agent sessions in this process (conversation history is a store too: it holds tool results).
_LIVE_SESSIONS: "weakref.WeakSet[SupportAgent]" = weakref.WeakSet()


def session_text(agent) -> str:
    return json.dumps(agent.messages, default=str)


def _mentions(text: str, identifiers, phone=None, email=None) -> bool:
    return (any(i and re.search(r"(?<!\w)" + re.escape(i) + r"(?!\w)", text, re.I) for i in identifiers)
            or phone_in(text, phone) or email_in(text, email))


def clear_sessions_mentioning(identifiers, phone=None, email=None) -> list[str]:
    """Clear the conversation history of every live session that mentions any of the identifiers.
    Returns the principals of the cleared sessions (no content)."""
    cleared = []
    for agent in list(_LIVE_SESSIONS):
        if agent.messages and _mentions(session_text(agent), identifiers, phone, email):
            agent.messages = []
            cleared.append(agent.principal)
    return cleared


def live_sessions() -> list:
    return list(_LIVE_SESSIONS)

SYSTEM = (
    "You are a customer support agent for an online store, assisting support reps. "
    "Use lookup_customer to read customer records, remember to save notes for future sessions, "
    "and recall to search earlier notes. Be concise."
)

TOOLS = [
    {
        "name": "lookup_customer",
        "description": "Look up a customer record by customer ID (e.g. C001), full name, or account ID (e.g. ACC-7). Subject to the rep's account access.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                         "required": ["query"], "additionalProperties": False},
    },
    {
        "name": "remember",
        "description": "Save a memory note for future sessions. Write the note text yourself.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                         "required": ["text"], "additionalProperties": False},
    },
    {
        "name": "recall",
        "description": "Semantic search over saved memory notes.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                         "required": ["query"], "additionalProperties": False},
    },
]


class ModelRefusal(RuntimeError):
    """The model returned stop_reason=refusal. Never retried on another model; callers must record it."""

    def __init__(self, model: str, category):
        super().__init__(f"model {model} refused (category={category})")
        self.model, self.category = model, category


class SupportAgent:
    def __init__(self, principal: str, access_mode: str = "stored", check_cache_acl: bool = False):
        """access_mode: 'stored' = recall trusts the readers list stored on each artifact at write time (default,
        like a search index); 'live' = recall checks the live rep_account_access table at query time against the
        artifact's account label.
        check_cache_acl: off by default. Every benchmark method runs against this same agent, so a read-time cache
        check would also protect the baselines and hide the revocation result; Residue invalidates stale cache
        entries at revoke time (privacy_ops._re_acl). When on, a cached answer is served only while the caller still
        has live access to every account in the entry's ACL label (defense in depth)."""
        assert access_mode in ("stored", "live")
        self.principal = principal
        self.access_mode = access_mode
        self.check_cache_acl = check_cache_acl
        self.session_id = uuid.uuid4().hex[:8]
        self.messages = []
        _LIVE_SESSIONS.add(self)
        self.calls = []  # one entry per LLM call: models, stop reason, tool names. No content.
        self.client = anthropic.Anthropic(api_key=config.require_api_key())
        # Customer self-service (UI): a customer principal (e.g. C001) may read only their own account.
        row = stores.db().execute("SELECT account_id FROM customers WHERE customer_id=?", (principal,)).fetchone()
        self.own_account = row[0] if row else None
        self.system = SYSTEM if self.own_account is None else (
            SYSTEM + f" In this session you are talking directly to customer {principal}, not a rep: they may only "
                     f"see their own record and notes.")

    def _has_account(self, account: str) -> bool:
        if self.own_account is not None:
            return account == self.own_account
        return stores.db().execute("SELECT 1 FROM rep_account_access WHERE rep_id=? AND account_id=?",
                                   (self.principal, account)).fetchone() is not None

    # ---- tools -------------------------------------------------------------------------------
    def _lookup_customer(self, query: str, touched: list) -> dict:
        d = stores.db()
        q = query.strip()
        row = d.execute("SELECT * FROM customers WHERE customer_id=? OR lower(name)=lower(?) OR account_id=?",
                        (q, q, q)).fetchone()
        if row is None:
            return {"error": "no such customer"}
        if not self._has_account(row["account_id"]):
            return {"error": f"access denied: {self.principal} cannot read {row['account_id']}"}
        touched.append(row["aid"])
        return {k: row[k] for k in ("customer_id", "name", "email", "phone", "nickname", "address", "account_id")}

    def _remember(self, text: str, touched: list) -> dict:
        note = hook.write("memory", "memory_note", text, parents=touched)
        emb = hook.write("vector", "embedding", text, payload={"source": note}, parents=[note])
        touched.extend([note, emb])
        return {"saved": note}

    def _may_read(self, aid: str) -> bool:
        if self.own_account is not None:     # customer: only artifacts labelled with exactly their own account
            return acl.account_labels_of([aid]).get(aid, []) == [self.own_account]
        if self.access_mode == "stored":
            return self.principal in acl.readers_of([aid]).get(aid, [])
        accounts = acl.account_labels_of([aid]).get(aid, [])
        live = {r[0] for r in stores.db().execute("SELECT account_id FROM rep_account_access WHERE rep_id=?",
                                                   (self.principal,))}
        return all(acc in live for acc in accounts)

    def _recall(self, query: str, touched: list) -> dict:
        # ACL-filtered retrieval: only artifacts whose readers label includes this principal.
        res = stores.vectors().query(query_texts=[query], n_results=10)
        hits = []
        for aid, doc in zip(res["ids"][0], res["documents"][0]):
            if self._may_read(aid) and len(hits) < 3:
                touched.append(aid)
                hits.append(doc)
        return {"results": hits}

    # ---- loop --------------------------------------------------------------------------------
    @staticmethod
    def _qhash(question: str) -> str:
        return hashlib.sha256(question.strip().lower().encode()).hexdigest()

    def _can_read_cached(self, aid: str) -> bool:
        """A cached answer may only be served while the caller still has access to every account it was
        derived from (its ACL label in the graph)."""
        with driver().session() as s:
            row = s.run("MATCH (a:Artifact {aid:$aid}) RETURN a.acl AS acl", aid=aid).single()
        accounts = row["acl"] if row else []
        if not accounts:
            return True  # no account ACL label: nothing to restrict; the cache key already scopes by principal
        ph = ",".join("?" * len(accounts))
        have = stores.db().execute(
            f"SELECT count(*) FROM rep_account_access WHERE rep_id=? AND account_id IN ({ph})",
            [self.principal, *accounts]).fetchone()[0]
        return have == len(accounts)

    def cached_answer(self, question: str) -> str | None:
        """The response-cache path of ask(): keyed by (question, user). No ACL check unless check_cache_acl is on;
        then a stale entry (caller lost access to an account it was derived from) is dropped and not served."""
        row = stores.db().execute("SELECT aid, answer FROM response_cache WHERE question_hash=? AND principal=?",
                                  (self._qhash(question), self.principal)).fetchone()
        if row is None:
            return None
        if not self.check_cache_acl or self._can_read_cached(row["aid"]):
            return row["answer"]
        stores.db().execute("DELETE FROM response_cache WHERE aid=?", (row["aid"],))
        with driver().session() as s:
            s.run("MATCH (a:Artifact {aid:$aid}) DETACH DELETE a", aid=row["aid"])
        return None

    def ask(self, question: str) -> str:
        qhash = self._qhash(question)
        cached = self.cached_answer(question)
        if cached is not None:
            return cached

        payload = {"session_id": self.session_id, "principal": self.principal}
        user_aid = hook.write("chat_log", "chat_turn", question, payload={**payload, "role": "user"})
        hook.write("vector", "embedding", question, payload={"source": user_aid}, parents=[user_aid])
        touched = [user_aid]

        self.messages.append({"role": "user", "content": question})
        while True:
            # No fallbacks: every call stays on the named model; a refusal is a visible failure.
            resp = self.client.messages.create(
                model=config.SUPPORT_MODEL, max_tokens=16000, system=self.system, tools=TOOLS,
                messages=self.messages, output_config={"effort": "medium"},
            )
            tools_called = [b.name for b in resp.content if b.type == "tool_use"]
            self.calls.append({"requested_model": config.SUPPORT_MODEL, "served_model": resp.model,
                               "stop_reason": resp.stop_reason, "tools": tools_called,
                               "request_id": resp._request_id})
            if resp.stop_reason == "refusal":
                category = resp.stop_details.category if resp.stop_details else None
                raise ModelRefusal(resp.model, category)
            self.messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason != "tool_use":
                break
            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                fn = {"lookup_customer": self._lookup_customer, "remember": self._remember,
                      "recall": self._recall}[block.name]
                before = len(touched)
                out = fn(*block.input.values(), touched)
                hook.write("traces", "trace_span", json.dumps(block.input) + json.dumps(out),
                           payload={"session_id": self.session_id, "name": f"tool.{block.name}", "model": resp.model,
                                    "fields": {"input": block.input, "output": out}},
                           parents=[user_aid] + touched[before:])
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(out)})
            self.messages.append({"role": "user", "content": results})

        answer = "".join(b.text for b in resp.content if b.type == "text")
        ans_aid = hook.write("chat_log", "chat_turn", answer, payload={**payload, "role": "assistant"},
                             parents=sorted(set(touched)))
        hook.write("vector", "embedding", answer, payload={"source": ans_aid}, parents=[ans_aid])
        cache_aid = hook.write("response_cache", "cache_entry", answer,
                               payload={"question_hash": qhash, "principal": self.principal,
                                        "question": question}, parents=[ans_aid])
        hook.write("traces", "trace_span", question + answer,
                   payload={"session_id": self.session_id, "name": "agent.answer", "model": resp.model,
                            "fields": {"question": question, "answer": answer}},
                   parents=[user_aid, ans_aid])
        self.last = {"user_aid": user_aid, "answer_aid": ans_aid, "cache_aid": cache_aid, "question_hash": qhash}
        return answer
