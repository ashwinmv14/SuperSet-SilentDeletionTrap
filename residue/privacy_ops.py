"""Privacy Ops Agent (RESIDUE_PLAN.md section 4.3).

Ticket (from the privacy/security team) -> graph query for every affected artifact -> LLM proposes exactly one
action per artifact -> code validates the plan -> deterministic executors -> vector-store physical purge ->
graph cleanup + hashed receipt.

The planning LLM sees only artifact metadata (IDs, kinds, subject counts, lineage edges), never content.
"""
import hashlib
import json
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

import anthropic

from residue import acl, config, hook, keys, stores
from residue.graph import driver

ACTIONS = ["hard_delete", "rebuild", "crypto_shred", "re_acl"]


# ---- tickets ---------------------------------------------------------------------------------
@dataclass
class Ticket:
    ticket_id: str
    type: str                 # ERASE | REVOKE
    customer_id: str = None   # ERASE
    principal: str = None     # REVOKE
    account: str = None       # REVOKE


def parse_ticket(text: str) -> Ticket:
    """e.g. 'DSR-001: erase customer C001' or 'ACCESS-002: revoke rep_a from account ACC-7'."""
    m = re.match(r"^\s*([A-Z]+-\d+):\s*erase customer\s+(.+?)\s*$", text, re.I)
    if m:
        who = m.group(2)
        row = stores.db().execute("SELECT customer_id FROM customers WHERE customer_id=? OR lower(name)=lower(?)",
                                  (who, who)).fetchone()
        if row is None:
            raise ValueError(f"ticket {m.group(1)}: unknown customer")
        return Ticket(m.group(1), "ERASE", customer_id=row[0])
    m = re.match(r"^\s*([A-Z]+-\d+):\s*revoke\s+(\w+)\s+from\s+(?:account\s+)?(ACC-\d+)\s*$", text, re.I)
    if m:
        return Ticket(m.group(1), "REVOKE", principal=m.group(2), account=m.group(3).upper())
    raise ValueError("unrecognized ticket")


# ---- affected artifacts ----------------------------------------------------------------------
def _artifact_rows(seed_match: str, **params) -> list[dict]:
    q = f"""
    {seed_match}
    MATCH (a)-[:DERIVED_INTO*0..]->(d:Artifact)
    WITH DISTINCT d
    OPTIONAL MATCH (s:Subject)-[:MENTIONED_IN]->(d)
    OPTIONAL MATCH (p:Artifact)-[:DERIVED_INTO]->(d)
    OPTIONAL MATCH (d)-[:DERIVED_INTO]->(c:Artifact)
    RETURN d.aid AS aid, d.store AS store, d.kind AS kind, d.acl AS acl, d.readers AS readers,
           collect(DISTINCT s.sid) AS sids, collect(DISTINCT p.aid) AS parents, collect(DISTINCT c.aid) AS children
    ORDER BY store, aid
    """
    with driver().session() as s:
        return s.run(q, **params).data()


def affected(ticket: Ticket) -> list[dict]:
    if ticket.type == "ERASE":
        sid = hook.subject_id(ticket.customer_id)
        rows = _artifact_rows("MATCH (:Subject {sid:$sid})-[:MENTIONED_IN]->(a:Artifact)", sid=sid)
        for r in rows:
            r["other_subjects"] = len([x for x in r["sids"] if x != sid])
        return rows
    rows = _artifact_rows("MATCH (:Account {acc_id:$acc})-[:CONTAINS]->(a:Artifact)", acc=ticket.account)
    for r in rows:
        r["other_subjects"] = None
    return rows


# ---- legality + validation (code verifies) ---------------------------------------------------
def legal_actions(art: dict, ticket: Ticket) -> set[str]:
    if ticket.type == "REVOKE":
        return {"re_acl"}
    kind = art["kind"]
    if kind == "trace_span":
        return {"crypto_shred"}                      # append-only store
    if kind == "memory_note":
        return {"rebuild", "hard_delete"} if art["other_subjects"] else {"hard_delete"}
    if kind == "embedding":
        return {"rebuild", "hard_delete"}            # rebuild only valid if parent note is rebuilt (checked below)
    return {"hard_delete"}                           # db_row, chat_turn, cache_entry


def validate_plan(plan: list[dict], arts: list[dict], ticket: Ticket) -> list[str]:
    errors = []
    by_aid = {a["aid"]: a for a in arts}
    seen = {}
    for step in plan:
        aid, action = step.get("aid"), step.get("action")
        if aid not in by_aid:
            errors.append(f"{aid}: not an affected artifact")
            continue
        if aid in seen:
            errors.append(f"{aid}: more than one action")
            continue
        seen[aid] = action
        if action not in legal_actions(by_aid[aid], ticket):
            errors.append(f"{aid}: action {action} not legal for {by_aid[aid]['kind']}"
                          f" (legal: {sorted(legal_actions(by_aid[aid], ticket))})")
    for aid in by_aid:
        if aid not in seen:
            errors.append(f"{aid}: no action")
    for aid, action in seen.items():
        a = by_aid[aid]
        if a["kind"] == "embedding" and action == "rebuild":
            notes = [p for p in a["parents"] if seen.get(p) == "rebuild" and by_aid.get(p, {}).get("kind") == "memory_note"]
            if not notes:
                errors.append(f"{aid}: embedding rebuild requires its parent memory note to be rebuilt")
    return errors


# ---- the agent -------------------------------------------------------------------------------
PLAN_SYSTEM = """You are the Privacy Ops planner. A privacy ticket affects the artifacts listed below (metadata only).
Propose exactly one action per artifact:
- hard_delete: remove the artifact entirely.
- rebuild: regenerate a memory note that also mentions OTHER customers (other_subjects > 0) from its remaining
  sources, so other customers keep their data; an embedding may be rebuilt only together with its parent note.
- crypto_shred: for append-only trace spans: destroy the erased subject's key.
- re_acl: for access revocations: re-label who may read the artifact and invalidate cached answers.
Rules: ERASE tickets never use re_acl. Customer DB rows, chat turns and cache entries are hard_delete.
Trace spans are always crypto_shred on ERASE. REVOKE tickets use re_acl for every artifact.
Prefer rebuild over hard_delete for mixed-subject memory notes, to preserve other customers' data.
Give a short reason per artifact."""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {"actions": {"type": "array", "items": {
        "type": "object",
        "properties": {"aid": {"type": "string"}, "action": {"type": "string", "enum": ACTIONS},
                       "reason": {"type": "string"}},
        "required": ["aid", "action", "reason"], "additionalProperties": False}}},
    "required": ["actions"], "additionalProperties": False,
}

REBUILD_SYSTEM = ("You rewrite customer-support memory notes. Use ONLY the facts in the source records given. "
                  "Do not add facts. One source is the original note with an erased customer's details replaced by "
                  "[removed]: keep the shared context (the incident, place, order issue) and the facts about the "
                  "remaining customers, but never mention, hint at or refer to the erased customer, and never write "
                  "[removed]. Write one concise note (2-4 sentences). Output only the note text.")

REDACTED = "[removed]"

RESIDUAL_SYSTEM = ("You audit a rebuilt customer-support memory note after one customer was erased. You get the ORIGINAL "
                   "note with the erased customer's identifiers replaced by [removed], and the REBUILT note. Count the "
                   "statements in the REBUILT note that convey anything about the erased customer: facts that in the "
                   "original applied only to [removed], or any reference to them (e.g. 'another customer', 'a second "
                   "person', 'their household member'). Facts that the original states about the remaining customers, "
                   "including a shared incident stated about a remaining customer, do not count.")

RESIDUAL_SCHEMA = {"type": "object", "properties": {"statements_about_erased": {"type": "integer"}},
                   "required": ["statements_about_erased"], "additionalProperties": False}


def _name_tokens(name: str | None) -> list[str]:
    return [t for t in re.split(r"[\s.,'-]+", name or "") if len(t) >= 3]


def name_parts(name: str | None, other_names=()) -> list[str]:
    """First/last name tokens (3+ chars), so 'Jane' alone is caught, not only 'Jane Doe'. Tokens that appear in any
    other customer's name are dropped: redacting or leak-flagging them would hit that other customer (e.g. one
    customer's first name is another's surname) and turn a valid rebuild into a hard delete."""
    taken = {t.lower() for n in other_names for t in _name_tokens(n)}
    return [t for t in _name_tokens(name) if t.lower() not in taken]


def _ident_re(ident: str) -> str:
    # whole-token match: 'Doe' must not match 'Doesn't'
    return r"(?<!\w)" + re.escape(ident) + r"(?!\w)"


def redact(text: str, identifiers) -> str:
    """Deterministically replace every identifier (case-insensitive, whole token, longest first) with [removed]."""
    for ident in sorted({i for i in identifiers if i}, key=len, reverse=True):
        text = re.sub(_ident_re(ident), REDACTED, text, flags=re.I)
    return text


def leaked_identifiers(text: str, identifiers) -> list[str]:
    found = [i for i in identifiers if i and re.search(_ident_re(i), text, re.I)]
    return found + ([REDACTED] if REDACTED in text else [])


class PrivacyOpsAgent:
    def __init__(self, model: str = config.SUPPORT_MODEL):
        self.model = model
        self.client = anthropic.Anthropic(api_key=config.require_api_key())
        self.calls = []   # model logging: requested vs served, per call
        self.log = []     # structured execution log (IDs, counts, hashes only)

    def _call(self, purpose: str, **kw):
        resp = self.client.messages.create(model=self.model, max_tokens=16000,
                                           output_config={"effort": "medium", **kw.pop("output_config", {})}, **kw)
        self.calls.append({"purpose": purpose, "requested_model": self.model, "served_model": resp.model,
                           "stop_reason": resp.stop_reason, "request_id": resp._request_id})
        if resp.stop_reason == "refusal":
            raise RuntimeError(f"{purpose}: model {resp.model} refused")
        return "".join(b.text for b in resp.content if b.type == "text")

    # -- plan --
    def propose_plan(self, ticket: Ticket, arts: list[dict], max_attempts: int = 2) -> list[dict]:
        listing = [{"aid": a["aid"], "store": a["store"], "kind": a["kind"], "other_subjects": a["other_subjects"],
                    "parents": a["parents"], "children": a["children"]} for a in arts]
        prompt = f"Ticket type: {ticket.type}\nAffected artifacts ({len(arts)}):\n{json.dumps(listing, indent=1)}"
        messages = [{"role": "user", "content": prompt}]
        for attempt in range(1, max_attempts + 1):
            text = self._call("plan", system=PLAN_SYSTEM, messages=messages,
                              output_config={"format": {"type": "json_schema", "schema": PLAN_SCHEMA}})
            plan = json.loads(text)["actions"]
            errors = validate_plan(plan, arts, ticket)
            self.log.append({"step": "plan", "attempt": attempt, "n_actions": len(plan), "valid": not errors,
                             "errors": errors})
            if not errors:
                return plan
            messages += [{"role": "assistant", "content": text},
                         {"role": "user", "content": "The plan was rejected by validation:\n- " + "\n- ".join(errors)
                          + "\nReturn a corrected full plan."}]
        raise RuntimeError(f"plan rejected after {max_attempts} attempts: {errors}")

    # -- executors --
    def _hard_delete(self, art: dict):
        d, aid, store = stores.db(), art["aid"], art["store"]
        if store == "vector":
            stores.vectors().delete(ids=[aid])
        elif store == "customer_db":
            d.execute("DELETE FROM customers WHERE aid=?", (aid,))
        elif store == "traces":
            raise ValueError("traces are append-only; hard_delete is illegal")
        else:
            d.execute(f"DELETE FROM {stores.SQLITE_STORES[store]} WHERE aid=?", (aid,))
        with driver().session() as s:
            s.run("MATCH (a:Artifact {aid:$aid}) DETACH DELETE a", aid=aid)

    def _source_text(self, aid: str) -> str | None:
        d = stores.db()
        kind = aid.split(":")[0]
        if kind == "db_row":
            r = d.execute("SELECT customer_id,name,email,phone,nickname,address,account_id FROM customers WHERE aid=?",
                          (aid,)).fetchone()
            return json.dumps(dict(r)) if r else None
        table = {"chat_turn": ("chat_log", "content"), "memory_note": ("memory", "content"),
                 "cache_entry": ("response_cache", "answer")}.get(kind)
        if table:
            r = d.execute(f"SELECT {table[1]} FROM {table[0]} WHERE aid=?", (aid,)).fetchone()
            return r[0] if r else None
        return None

    def _rebuild(self, note: dict, embeddings: list[dict], sid: str, identifiers: list[str]) -> dict:
        """Regenerate a mixed note from its remaining parents plus a redacted copy of the original; verify (identifier
        check + residual-fact audit); re-embed; re-link, recording the redacted input as a REBUILT_FROM edge."""
        with driver().session() as s:
            remaining = [r["aid"] for r in s.run(
                "MATCH (p:Artifact)-[:DERIVED_INTO]->(:Artifact {aid:$aid}) "
                "WHERE NOT EXISTS { MATCH (:Subject {sid:$sid})-[:MENTIONED_IN]->(p) } RETURN p.aid AS aid",
                aid=note["aid"], sid=sid)]
        sources = [(a, self._source_text(a)) for a in remaining]
        sources = [(a, t) for a, t in sources if t]
        if not sources:
            return {"aid": note["aid"], "result": "fallback_hard_delete", "why": "no remaining parents"}
        # The chat turn that carried the shared context also names the erased subject, so it is excluded from
        # `remaining`; without this the rebuilt note keeps only the other customers' DB rows and loses the incident.
        original = self._source_text(note["aid"])
        context = [(f"{note['aid']} original, erased customer redacted", redact(original, identifiers))] if original else []
        prompt = "Source records:\n" + "\n".join(f"[{a}] {t}" for a, t in sources + context)
        new_text = self._call("rebuild", system=REBUILD_SYSTEM, messages=[{"role": "user", "content": prompt}]).strip()
        leaked = leaked_identifiers(new_text, identifiers)
        if leaked:
            return {"aid": note["aid"], "result": "fallback_hard_delete",
                    "why": f"{len(leaked)} erased-subject identifiers present in regenerated text"}
        # Check 2: non-identifier facts about the erased customer ("she was double-charged") cannot be caught by the
        # identifier check. An LLM audit compares the rebuilt note with the REDACTED original only (no erased
        # personal data leaves the process). Fail closed: any finding or an unparseable answer -> hard delete.
        residual = None
        if context:
            residual = self._residual_facts(context[0][1], new_text)
            if residual != 0:
                return {"aid": note["aid"], "result": "fallback_hard_delete",
                        "why": "residual-fact check failed" if residual is None
                        else f"residual-fact check: {residual} statements about the erased customer"}
        info = hook.rewrite(note["aid"], new_text, parents=[a for a, _ in sources])
        for e in embeddings:
            hook.rewrite(e["aid"], new_text, parents=[note["aid"]], payload={"source": note["aid"]})
        if context:
            # Lineage for the redacted input: the note was rebuilt from a redacted copy of its own previous version.
            # A separate edge type (not DERIVED_INTO) so descendant queries are unchanged; content-free properties.
            with driver().session() as s:
                s.run("MATCH (a:Artifact {aid:$aid}) CREATE (a)-[:REBUILT_FROM {context:'redacted_original', "
                      "context_sha:$sha, identifiers_redacted:$n, residual_statements:$r, ts:$ts}]->(a)",
                      aid=note["aid"], sha=hashlib.sha256(context[0][1].encode()).hexdigest()[:12],
                      n=len({i for i in identifiers if i and re.search(_ident_re(i), original, re.I)}),
                      r=residual, ts=datetime.now(timezone.utc).isoformat())
        return {"aid": note["aid"], "result": "rebuilt", "parents_used": [a for a, _ in sources],
                "redacted_context": bool(context), "residual_statements": residual,
                "embeddings_reembedded": [e["aid"] for e in embeddings], "subjects_after": len(info["subjects"]),
                "acl_after": info["acl"], "text_sha": hashlib.sha256(new_text.encode()).hexdigest()[:12]}

    def _residual_facts(self, redacted_original: str, rebuilt: str) -> int | None:
        """Number of statements in the rebuilt note about the erased customer, or None if the audit failed."""
        try:
            text = self._call("residual_check", system=RESIDUAL_SYSTEM, messages=[{"role": "user", "content":
                              f"ORIGINAL (redacted):\n{redacted_original}\n\nREBUILT:\n{rebuilt}"}],
                              output_config={"format": {"type": "json_schema", "schema": RESIDUAL_SCHEMA}})
            n = json.loads(text)["statements_about_erased"]
            return n if isinstance(n, int) and n >= 0 else None
        except (ValueError, KeyError, TypeError):
            return None

    def _crypto_shred(self, sid: str, span_aids: list[str]) -> dict:
        destroyed = keys.destroy(sid)
        wanted, fields, unreadable = set(span_aids), 0, 0
        if config.TRACES_PATH.exists():
            for line in config.TRACES_PATH.read_text().splitlines():
                span = json.loads(line)
                if span["aid"] not in wanted:
                    continue
                for f in span["fields"].values():
                    if "ct" in f and sid in f["enc_sids"]:
                        fields += 1
                        unreadable += keys.decrypt(f["ct"], f["enc_sids"]) is None
        with driver().session() as s:
            s.run("UNWIND $aids AS aid MATCH (a:Artifact {aid:aid}) SET a.shredded = true", aids=span_aids)
        return {"key_destroyed": destroyed, "spans": len(span_aids), "subject_fields": fields,
                "undecryptable": unreadable}

    def _re_acl(self, arts: list[dict], ticket: Ticket) -> dict:
        aids = [a["aid"] for a in arts]
        before = acl.readers_of(aids)
        acl.refresh(aids)
        after = acl.readers_of(aids)
        invalidated = []
        for a in arts:
            if a["kind"] != "cache_entry":
                continue
            row = stores.db().execute("SELECT principal FROM response_cache WHERE aid=?", (a["aid"],)).fetchone()
            if row and row["principal"] not in after.get(a["aid"], []):
                stores.db().execute("DELETE FROM response_cache WHERE aid=?", (a["aid"],))
                with driver().session() as s:
                    s.run("MATCH (x:Artifact {aid:$aid}) DETACH DELETE x", aid=a["aid"])
                invalidated.append(a["aid"])
        lost = sorted(aid for aid in aids if ticket.principal in before.get(aid, [])
                      and ticket.principal not in after.get(aid, []))
        return {"relabelled": len(aids), "principal_removed_from": len(lost),
                "cache_invalidated": invalidated}

    # -- vector store physical purge --
    def purge_vectors(self) -> dict:
        """Rebuild the collection from surviving items (ids, embeddings, documents, metadata), drop the old one,
        then VACUUM chroma.sqlite3. Checks the old collection's HNSW segment directory is gone."""
        name = config.CHROMA_COLLECTION
        col = stores.vectors()
        old_cid = str(col.id)
        con = sqlite3.connect(config.CHROMA_DIR / "chroma.sqlite3")
        old_segs = [r[0] for r in con.execute("SELECT id FROM segments WHERE collection=? AND scope='VECTOR'", (old_cid,))]
        con.close()
        dirs_before = {sg: (config.CHROMA_DIR / sg).is_dir() for sg in old_segs}

        data = col.get(include=["embeddings", "documents", "metadatas"])
        client = stores.chroma_client()
        tmp = client.create_collection(f"{name}_rebuild", embedding_function=stores.embedding_fn())
        if data["ids"]:
            tmp.add(ids=data["ids"], embeddings=[list(map(float, e)) for e in data["embeddings"]],
                    documents=data["documents"], metadatas=data["metadatas"])
        client.delete_collection(name)
        tmp.modify(name=name)
        stores.close()

        dirs_after_drop = {sg: (config.CHROMA_DIR / sg).is_dir() for sg in old_segs}
        removed_by_us = []
        for sg, exists in dirs_after_drop.items():
            if exists:   # Chroma left the old HNSW directory behind: remove it ourselves
                shutil.rmtree(config.CHROMA_DIR / sg)
                removed_by_us.append(sg)
        con = sqlite3.connect(config.CHROMA_DIR / "chroma.sqlite3")
        size_before = (config.CHROMA_DIR / "chroma.sqlite3").stat().st_size
        con.execute("VACUUM")
        con.close()
        size_after = (config.CHROMA_DIR / "chroma.sqlite3").stat().st_size
        return {"items_kept": len(data["ids"]), "old_vector_segments": old_segs,
                "old_hnsw_dir_existed": dirs_before, "old_hnsw_dir_after_drop": dirs_after_drop,
                "removed_by_residue": removed_by_us,
                "old_hnsw_dir_gone_now": {sg: not (config.CHROMA_DIR / sg).exists() for sg in old_segs},
                "vacuum_bytes": [size_before, size_after]}

    # -- receipt --
    def _receipt(self, ticket: Ticket, plan: list[dict], extra: dict) -> dict:
        body = {"ticket_id": ticket.ticket_id, "type": ticket.type,
                "subject_hash": hashlib.sha256(hook.subject_id(ticket.customer_id).encode()).hexdigest()
                if ticket.customer_id else None,
                "principal": ticket.principal, "account": ticket.account,
                "ts": datetime.now(timezone.utc).isoformat(),
                "plan_hash": hashlib.sha256(json.dumps(sorted((p["aid"], p["action"]) for p in plan)).encode()).hexdigest(),
                "action_counts": {a: sum(p["action"] == a for p in plan) for a in ACTIONS}}
        body["receipt_hash"] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        with driver().session() as s:
            s.run("CREATE (r:Receipt) SET r = $b, r.action_counts = $ac",
                  b={k: v for k, v in body.items() if k != "action_counts" and v is not None},
                  ac=json.dumps(body["action_counts"]))
        return body

    # -- entry point --
    def handle(self, ticket: Ticket) -> dict:
        arts = affected(ticket)
        if ticket.type == "REVOKE":
            # Source of truth first: the ACL table and the graph's CAN_READ edge.
            n = stores.db().execute("DELETE FROM rep_account_access WHERE rep_id=? AND account_id=?",
                                    (ticket.principal, ticket.account)).rowcount
            with driver().session() as s:
                s.run("MATCH (:Principal {pid:$p})-[r:CAN_READ]->(:Account {acc_id:$a}) DELETE r",
                      p=ticket.principal, a=ticket.account)
            self.log.append({"step": "acl_table", "rows_deleted": n})
        plan = self.propose_plan(ticket, arts)
        action = {p["aid"]: p["action"] for p in plan}
        by_aid = {a["aid"]: a for a in arts}
        result = {"ticket": ticket.__dict__, "affected": len(arts), "plan": plan}

        if ticket.type == "ERASE":
            sid = hook.subject_id(ticket.customer_id)
            row = stores.db().execute("SELECT * FROM customers WHERE customer_id=?", (ticket.customer_id,)).fetchone()
            others = [r[0] for r in stores.db().execute("SELECT name FROM customers WHERE customer_id != ?",
                                                         (ticket.customer_id,))]
            identifiers = ([row[k] for k in ("customer_id", "name", "email", "phone", "nickname", "address")]
                           + name_parts(row["name"], others)) if row else []
            account = row["account_id"] if row else None

            rebuilds = []
            for aid in [a for a, act in action.items() if act == "rebuild" and by_aid[a]["kind"] == "memory_note"]:
                embs = [by_aid[c] for c in by_aid[aid]["children"] if action.get(c) == "rebuild"]
                r = self._rebuild(by_aid[aid], embs, sid, identifiers)
                if r["result"] != "rebuilt":   # verification failed: hard delete the note and its embeddings
                    for x in [aid] + [e["aid"] for e in embs]:
                        action[x] = "hard_delete"
                rebuilds.append(r)
            result["rebuilds"] = rebuilds

            deleted = [a for a, act in action.items() if act == "hard_delete"]
            for aid in deleted:
                self._hard_delete(by_aid[aid])
            result["hard_deleted"] = len(deleted)

            spans = [a for a, act in action.items() if act == "crypto_shred"]
            result["crypto_shred"] = self._crypto_shred(sid, spans)

            stores.db().execute("DELETE FROM accounts WHERE customer_id=?", (ticket.customer_id,))
            if any(by_aid[a]["store"] == "vector" for a in action):
                result["vector_purge"] = self.purge_vectors()
            with driver().session() as s:
                s.run("MATCH (x:Subject {sid:$sid}) DETACH DELETE x", sid=sid)
                if account:
                    s.run("MATCH (:Account {acc_id:$a})-[r:CONTAINS]->() DELETE r", a=account)
        else:
            result["re_acl"] = self._re_acl([by_aid[a] for a, act in action.items() if act == "re_acl"], ticket)

        result["receipt"] = self._receipt(ticket, plan, {})
        result["log"], result["llm_calls"] = self.log, self.calls
        return result


# ---- skeleton behaviour (kept for the snapshot mutation test and as a naive reference) --------
def hard_delete_all(customer_id: str) -> list[dict]:
    """Block 1 skeleton: hard-delete every artifact linked to the subject (no rebuild, no shred, no purge)."""
    sid = hook.subject_id(customer_id)
    arts = affected(Ticket("SKELETON", "ERASE", customer_id=customer_id))
    d = stores.db()
    for a in arts:
        if a["store"] == "vector":
            stores.vectors().delete(ids=[a["aid"]])
        elif a["store"] == "customer_db":
            d.execute("DELETE FROM customers WHERE aid=?", (a["aid"],))
        elif a["store"] != "traces":
            d.execute(f"DELETE FROM {stores.SQLITE_STORES[a['store']]} WHERE aid=?", (a["aid"],))
    keys.destroy(sid)
    with driver().session() as s:
        s.run("UNWIND $aids AS aid MATCH (a:Artifact {aid:aid}) DETACH DELETE a", aids=[a["aid"] for a in arts])
        s.run("MATCH (s:Subject {sid:$sid}) DETACH DELETE s", sid=sid)
    return arts
