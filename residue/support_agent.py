"""Minimal Support Agent: manual Anthropic tool-use loop with lookup_customer, remember, recall.

Every write (chat turns, memory notes, embeddings, cache entries) goes through the Write Hook.
"""
import hashlib
import json
import uuid

import anthropic

from residue import acl, config, hook, stores
from residue.graph import driver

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


class SupportAgent:
    def __init__(self, principal: str, check_cache_acl: bool = False):
        self.principal = principal
        # Off by default: every benchmark method (M1, M2, Residue) runs against this same agent, so a read-time
        # cache check here would also protect the baselines and hide the revocation result. Residue invalidates
        # stale cache entries at revoke time (privacy_ops._re_acl). Turn on only as defense in depth outside the
        # benchmark. See README.md, "Review notes".
        self.check_cache_acl = check_cache_acl
        self.session_id = uuid.uuid4().hex[:8]
        self.messages = []
        self.calls = []  # one entry per LLM call: models, stop reason, tool names. No content.
        self.client = anthropic.Anthropic(api_key=config.require_api_key())

    # ---- tools -------------------------------------------------------------------------------
    def _lookup_customer(self, query: str, touched: list) -> dict:
        d = stores.db()
        q = query.strip()
        row = d.execute("SELECT * FROM customers WHERE customer_id=? OR lower(name)=lower(?) OR account_id=?",
                        (q, q, q)).fetchone()
        if row is None:
            return {"error": "no such customer"}
        ok = d.execute("SELECT 1 FROM rep_account_access WHERE rep_id=? AND account_id=?",
                       (self.principal, row["account_id"])).fetchone()
        if not ok:
            return {"error": f"access denied: {self.principal} cannot read {row['account_id']}"}
        touched.append(row["aid"])
        return {k: row[k] for k in ("customer_id", "name", "email", "phone", "nickname", "address", "account_id")}

    def _remember(self, text: str, touched: list) -> dict:
        note = hook.write("memory", "memory_note", text, parents=touched)
        emb = hook.write("vector", "embedding", text, payload={"source": note}, parents=[note])
        touched.extend([note, emb])
        return {"saved": note}

    def _recall(self, query: str, touched: list) -> dict:
        # ACL-filtered retrieval: only artifacts whose readers label includes this principal.
        res = stores.vectors().query(query_texts=[query], n_results=10)
        readers = acl.readers_of(res["ids"][0])
        hits = []
        for aid, doc in zip(res["ids"][0], res["documents"][0]):
            if self.principal in readers.get(aid, []) and len(hits) < 3:
                touched.append(aid)
                hits.append(doc)
        return {"results": hits}

    # ---- loop --------------------------------------------------------------------------------
    def _can_read_cached(self, aid: str) -> bool:
        """A cached answer may only be served while the caller still has access to every account it was
        derived from (its ACL label in the graph). If the caller has lost access to any of them, the entry
        is stale and must not be served. This closes the read path that otherwise bypasses the ACL check
        done by lookup_customer at read time."""
        with driver().session() as s:
            row = s.run("MATCH (a:Artifact {aid:$aid}) RETURN a.acl AS acl", aid=aid).single()
        accounts = row["acl"] if row else []
        if not accounts:
            return True  # no account ACL label: nothing to restrict; the cache key already scopes by principal
        d = stores.db()
        ph = ",".join("?" * len(accounts))
        have = d.execute(
            f"SELECT count(*) FROM rep_account_access WHERE rep_id=? AND account_id IN ({ph})",
            [self.principal, *accounts],
        ).fetchone()[0]
        return have == len(accounts)

    def ask(self, question: str) -> str:
        qhash = hashlib.sha256(question.strip().lower().encode()).hexdigest()
        cached = stores.db().execute(
            "SELECT aid, answer FROM response_cache WHERE question_hash=? AND principal=?", (qhash, self.principal)
        ).fetchone()
        if cached:
            if not self.check_cache_acl or self._can_read_cached(cached["aid"]):
                return cached["answer"]
            # Stale entry: the caller no longer has access to an account this answer was derived from.
            # Drop it so it is never served again and a fresh (access-checked) answer is generated.
            stores.db().execute("DELETE FROM response_cache WHERE aid=?", (cached["aid"],))
            with driver().session() as s:
                s.run("MATCH (a:Artifact {aid:$aid}) DETACH DELETE a", aid=cached["aid"])

        payload = {"session_id": self.session_id, "principal": self.principal}
        user_aid = hook.write("chat_log", "chat_turn", question, payload={**payload, "role": "user"})
        hook.write("vector", "embedding", question, payload={"source": user_aid}, parents=[user_aid])
        touched = [user_aid]

        self.messages.append({"role": "user", "content": question})
        while True:
            # No fallbacks: every call stays on the named model; a refusal is a visible failure.
            resp = self.client.messages.create(
                model=config.SUPPORT_MODEL, max_tokens=16000, system=SYSTEM, tools=TOOLS,
                messages=self.messages, output_config={"effort": "medium"},
            )
            tools_called = [b.name for b in resp.content if b.type == "tool_use"]
            self.calls.append({"requested_model": config.SUPPORT_MODEL, "served_model": resp.model,
                               "stop_reason": resp.stop_reason, "tools": tools_called,
                               "request_id": resp._request_id})
            if resp.stop_reason == "refusal":
                category = resp.stop_details.category if resp.stop_details else None
                raise RuntimeError(f"model {resp.model} refused (category={category})")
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
                               payload={"question_hash": qhash, "principal": self.principal}, parents=[ans_aid])
        hook.write("traces", "trace_span", question + answer,
                   payload={"session_id": self.session_id, "name": "agent.answer", "model": resp.model,
                            "fields": {"question": question, "answer": answer}},
                   parents=[user_aid, ans_aid])
        self.last = {"user_aid": user_aid, "answer_aid": ans_aid, "cache_aid": cache_aid, "question_hash": qhash}
        return answer
