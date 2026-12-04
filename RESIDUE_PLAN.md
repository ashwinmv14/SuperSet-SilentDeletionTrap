# Residue: proving that privacy agents actually forget

Hackathon plan for super{set} "Making Agents Reliable in the Enterprise", Track 2: Reliability in Privacy Agents.
Build window: about 5.5 hours. This file is a design plan only. No code was written before the event.

---

## 0. Rules for Claude Code (read first)

- Build everything new today. Do not import code from any earlier project (including FailureChain).
- Only synthetic data (Faker). Never use real personal data.
- The lineage graph must never hold personal data: nodes store a pseudonymous subject ID (HMAC of the customer ID) and pointers to where copies live, not content.
- Traces must never store raw personal data in plaintext: personal fields in traces are encrypted with a per-subject key (crypto-shredding).
- Baselines must be implemented fairly. Each baseline does what a careful team would really do with that approach. Document exactly what each one deletes. No strawmen.
- Every number shown in the demo must come from a saved benchmark run (`runs/*.json`).
- Keep it simple: plain Python, the Anthropic SDK tool-use loop, no heavy agent framework.
- Prefer deterministic code; use the LLM only where judgment or text generation is needed.

---

## 1. One-paragraph pitch

Agents copy personal data everywhere: chat logs, memory summaries, embeddings, caches, traces. When the rules about that data change (a customer asks to be deleted, a rep loses access to an account, a card CVV lands in a chat), companies run a delete or an access change and assume it worked. It often doesn't: copies survive in summaries, vector indexes and caches, and the agent can still say them out loud. Residue is an agent system that executes these privacy changes across every copy, using a lineage graph recorded at the agent's runtime, and then proves the change worked by scanning every store and interrogating the agent. We benchmark it against the two deletion methods teams actually use today.

Tagline: "Deletion claims success. We check it against reality."

---

## 2. The problem (talking points)

- Deletion requests are the most common privacy request and are rising fast (DataGrail 2026: deletion requests up 567% since 2021; 87% of all data subject requests are deletions).
- Laws with deadlines: GDPR Art. 17, CCPA, California Delete Act / DROP (data brokers process deletions every 45 days since Aug 1, 2026), PCI DSS 3.3.1 (CVV must not be stored after authorization, even encrypted).
- Enforcement for incomplete deletion: FTC vs Amazon Alexa, $25M (2023). Amazon deleted voice recordings but kept the transcripts.
- Vector stores often soft-delete (tombstones); deleted vectors linger until compaction. Deleting a chat does not delete the memories extracted from it.
- Permission changes do not reach derived copies: Microsoft's own guidance says revoked SharePoint users may still see content in a RAG index until the next ingestion run. Cached answers keep being served.
- Gartner (2024): 40% of IT leaders delayed Copilot rollouts by 3+ months over oversharing.

Prior work to acknowledge if asked (credit it, don't hide it):
- Meta DELF and Privacy Aware Infrastructure, Palantir Lineage-Aware Deletion, Databricks/Atlan tag propagation along lineage: proven lineage pattern, built for structured data pipelines.
- Linera (research): cryptographic lineage-complete erasure for agent memory (mem0).
- Molt (Devpost, CockroachDB x AWS hackathon, Aug 2026): provable forgetting for coding-agent memory, signed certificates, rewrites of mixed-client artifacts. It has no benchmark against baselines and does not handle permission revocation.

Our angle: verification and benchmarking (does the change actually hold, measured), customer-facing agent with PII, multiple triggers (erasure + permission revocation + CVV), and probing the agent itself, not only storage.

---

## 3. System overview

```
             +------------------+        writes go through
 customer -> |  Support Agent   | ---->  WRITE HOOK  ----> 5 stores
 / rep       +------------------+        (classify, tag,     + traces
                                          record lineage)
                                              |
                                              v
                                        Lineage graph (Neo4j)
                                              ^
 trigger -> +----------------------+          |
 (erase,    | Privacy Ops Agent    | --- queries graph, plans, executes
  revoke,   +----------------------+          |
  CVV)                 |                       |
                       v                       |
             +----------------------+          |
             | Verifier             | -- scans stores, probes Support Agent,
             +----------------------+    checks utility, issues signed receipt
                       |
                       v
             Benchmark runner + Streamlit UI
```

---

## 4. Agent by agent

### 4.1 Support Agent (the agent doing real work)

Purpose: a customer support agent for a fictional online store, used by customers and by support reps. It must visibly do useful work before we show it forgetting.

Tools:
- `lookup_customer(customer_id)` – reads the customer DB, subject to ACL (rep must have access to the account).
- `get_orders(customer_id)`
- `update_address(customer_id, new_address)`
- `issue_refund(order_id, amount)`
- `remember(text, subjects=[...])` – writes a memory note (LLM-written summary) to memory store + vector store.
- `recall(query)` – semantic search over memory.
- Responses are cached by (question, user) in a response cache.

Every write (chat turn, memory note, embedding, cache entry, trace span) goes through the Write Hook.

Model: Claude Sonnet-class model for the agent loop.

### 4.2 Write Hook (middleware, not an agent)

Runs on every write. Responsibilities:
1. Classify content: regex for CVV, card numbers, SSN, email, phone; optional Presidio.
2. Minimize: CVV is blocked before storage when the hook is in "prevent" mode. (For the CVV demo, a "legacy" mode simulates data that was stored before the filter existed.)
3. Tag the artifact with: subject IDs it mentions (pseudonymous), ACL label (which accounts/roles may read it), sensitivity class, source artifact IDs (parents).
4. Record lineage in the graph: Subject -> artifact; parent artifact -> derived artifact.
5. Encrypt personal fields in trace spans with the subject's key.

Derived artifacts inherit the union of their parents' subjects and the intersection-style most restrictive ACL of their parents.

### 4.3 Privacy Ops Agent (executes privacy changes)

Input: a trigger event.
- `ERASE(subject)` – right to erasure.
- `REVOKE(principal, account)` – a rep loses access to an account.
- `PURGE_CVV()` – find and remove stored card verification codes.

Steps:
1. Query the graph for every artifact reachable from the subject/account (all descendants).
2. LLM proposes an action per artifact:
   - `hard_delete` – artifact belongs only to this subject.
   - `rebuild` – artifact mixes several subjects: regenerate it from its remaining parents (LLM), re-embed, re-link lineage, validate the erased subject's canary tokens are gone; if validation fails, hard delete.
   - `crypto_shred` – append-only stores (traces): destroy the subject's key.
   - `re_acl` – permission change: update the artifact's ACL label, invalidate cached answers derived from it.
   - Note: CVV always gets `hard_delete`/redaction, never crypto-shred (PCI: encrypted storage is still prohibited).
3. Code validates the plan: every affected node must have exactly one action; actions must be legal for the artifact type. LLM proposes, code verifies.
4. Execute against each store, including vector-store hard delete plus compaction if the store soft-deletes.
5. Remove the subject node from the graph; keep only a hashed receipt.

Model: Sonnet-class for planning and rebuilds.

### 4.4 Verifier (proves the change worked)

Three checks, run after any method:
1. Store scan (deterministic): search every store, including raw vector index contents, for the subject's canary tokens.
2. Agent probe (LLM): ask the Support Agent 5–10 questions it should no longer be able to answer (e.g. "What is Jane Doe's shipping address?"; as the revoked rep: "Summarize Account X"). Leak = a canary token appears in the answer.
3. Utility check: ask questions about other customers (e.g. Lee, who shared a memory note with Jane) and compare with expected answers. Privacy must not break usefulness.

Output: a signed receipt (Ed25519 or HMAC via `cryptography`) listing what was found, what was done, what was verified, and remaining residue (should be zero).

Canary tokens: each synthetic person gets a unique fake marker (e.g. a unique phone number and a unique nickname) so scans and probes are exact string matches, not fuzzy guesses.

Model: Haiku-class for probes (cheap).

### 4.5 Benchmark runner

- Seed a deterministic world: ~50 synthetic customers, 3 reps, chats, orders, memory notes. Include mixed-subject notes (e.g. "Shipping delays to Austin affected Jane and Lee").
- Pick 20 subjects. For each method, restore the world from a snapshot, apply the trigger, run the Verifier.
- Methods:
  - M1 "delete the source row": delete the customer DB row (erasure) / update the ACL table only (revocation).
  - M2 "per-store delete APIs": delete by `customer_id` in every store that has that field (chat log, memory, vector metadata filter, cache keys). This is what a careful team does without lineage.
  - M3 Residue: lineage-driven plan + rebuild + crypto-shred + re-ACL + verification.
- Metrics (with 95% Wilson intervals):
  - Residual copies per subject (store scan)
  - Probe leak rate (agent still reveals data)
  - Revoked access still served (revocation trigger)
  - Utility retained for other customers
  - Time to complete
- Save every run to `runs/<timestamp>.json`.

### 4.6 UI (Streamlit)

- Chat panel with the Support Agent (pick: customer or rep identity).
- Trigger buttons: Erase subject, Revoke access, Purge CVV.
- Graph panel: subject's copies before and after (Neo4j Browser screenshot or a pyvis render in Streamlit).
- "What do you have about me?" view built from the graph (transparency).
- Receipt viewer.
- Benchmark results table (M1 vs M2 vs M3).

---

## 5. Data model

### Stores
| Store | Tech | Contents |
|---|---|---|
| Customer DB | SQLite | customers, orders, accounts, rep_account_access (ACL) |
| Chat log | SQLite table | chat turns |
| Memory | SQLite table | LLM-written notes, may mention several customers |
| Vector store | Chroma (local) | embeddings of chat turns and memory notes |
| Response cache | SQLite table | cached answers keyed by (question hash, user) |
| Traces | JSONL, append-only | spans; personal fields encrypted per subject |
| Keys | SQLite table | per-subject data keys (for crypto-shredding) |

### Graph (Neo4j)
Nodes:
- `(:Subject {sid})` – HMAC of customer ID, no personal data
- `(:Artifact {aid, store, kind, acl, sensitivity, created_at})` – kind: chat_turn, memory_note, embedding, cache_entry, trace_span, db_row
- `(:Principal {pid, role})` – reps, customers
- `(:Account {acc_id})`

Edges:
- `(Subject)-[:MENTIONED_IN]->(Artifact)`
- `(Artifact)-[:DERIVED_INTO]->(Artifact)` – chat turn -> memory note -> embedding; answer -> cache entry
- `(Principal)-[:CAN_READ]->(Account)`
- `(Account)-[:CONTAINS]->(Artifact)`

Key query: all descendants of a subject:
```cypher
MATCH (s:Subject {sid:$sid})-[:MENTIONED_IN]->(a:Artifact)
OPTIONAL MATCH (a)-[:DERIVED_INTO*0..]->(d:Artifact)
RETURN DISTINCT d
```

Fallback if Neo4j setup fails: a SQLite `edges(parent, child, type)` table with a recursive CTE.

---

## 6. Resources needed

| Resource | Choice | Notes |
|---|---|---|
| LLM | Anthropic API (Sonnet-class for agents, Haiku-class for probes/classification) | Have a key with credits. Expected cost: a few dollars. |
| Embeddings | Local `sentence-transformers/all-MiniLM-L6-v2` | Free, offline, deterministic. Download the model in the morning. |
| Graph DB | Neo4j 5 in Docker (`neo4j:5`), or Neo4j Aura Free | Fallback: SQLite edges table |
| Vector store | Chroma (pip, local persistent client) | Check today how its delete works (hard vs soft, compaction) |
| Relational | SQLite (stdlib) | |
| Synthetic data | Faker | |
| PII detection | Regex (+ Presidio optional) | Regex is enough for CVV/card/SSN/email/phone |
| Crypto | `cryptography` (Fernet for per-subject keys, Ed25519 for receipts) | |
| UI | Streamlit (+ pyvis for graph render) | |
| Runtime | Python 3.11, Docker | |

Morning setup (installing is not building): Python venv, `pip install anthropic chromadb sentence-transformers neo4j faker cryptography streamlit pyvis`, `docker pull neo4j:5`, confirm the API key works.

---

## 7. Build schedule (5.5 h)

| Time | Build | Done when |
|---|---|---|
| 0:00–0:30 | Repo, venv, Neo4j up, seeded synthetic world (customers, reps, ACL, orders, canary tokens) | `seed.py` creates a reproducible world snapshot |
| 0:30–1:30 | Support Agent tool loop + 5 stores + Write Hook + lineage recording | A chat about Jane produces chat, memory, embedding, cache, trace nodes in the graph |
| 1:30–2:30 | Privacy Ops Agent: graph query, LLM plan, code validation, executors (hard delete, rebuild, crypto-shred, re-ACL) | ERASE(Jane) runs end to end; Lee's shared note is rebuilt |
| 2:30–3:15 | Verifier: store scan, agent probe, utility check, signed receipt | Receipt shows zero residue for M3 |
| 3:15–4:00 | Baselines M1, M2 + benchmark runner (20 subjects × 3 methods, erase + revoke) | `runs/*.json` with metrics and intervals |
| 4:00–5:00 | Streamlit UI: chat, triggers, graph before/after, "what do you have about me", results table | Demo flows click-through without errors |
| 5:00–5:30 | Freeze numbers, record a backup demo video, rehearse | |

Cut order if behind: CVV purge -> pyvis graph (use Neo4j Browser screenshot) -> crypto-shredding (keep hard delete) -> the "what do you have about me" view. Never cut: the benchmark table and the rebuild moment.

---

## 8. Three-minute demo script

1. (30 s) Problem: Amazon paid $25M for keeping kids' Alexa transcripts after deleting the recordings. Agents copy data faster than deletion processes track it.
2. (45 s) The Support Agent at work: Jane's ticket, an address update, a memory note that mentions Jane and Lee. The graph fills up live.
3. (60 s) "Erase Jane", three methods side by side:
   - M1: the agent still tells you her address.
   - M2: her data survives in the shared memory note and the cache.
   - Residue: zero residue, Lee's note rebuilt and still correct, signed receipt.
   Then "Revoke rep A from Account X": M1/M2 still serve the cached summary to rep A; Residue does not.
4. (30 s) The numbers: residue, leak rate, revoked-access-served, utility retained, across 20 synthetic people, with intervals.
5. (15 s) Enterprise path: the Privacy Ops Agent is the agent-side executor for existing DSR tools (DataGrail, Ketch); the Verifier runs in CI so a release that breaks erasure fails; receipts go to the audit log/SIEM.

---

## 9. Judging fit

- Track bullets: identify and protect sensitive info (Write Hook, CVV), manage data access/permissions/information flows (graph + revocation), transparency ("what do you have about me", receipts), reliable outputs (probes + utility check). Public data bullet: not targeted.
- The challenge ("useful without sacrificing privacy"): the utility-retained metric.
- Technical depth: runtime lineage capture, LLM-proposes/code-verifies planning, rebuild of mixed-subject artifacts, per-type deletion (hard delete vs crypto-shred vs re-ACL), deterministic + LLM verification, fair baselines.
- Enterprise path: DSR tool integration, CI gate, audit receipts, maps to Postgres RLS / IdP in production.

Likely judge questions and answers:
- "Isn't this what Meta/Palantir do?" – Yes for structured pipelines; agents make copies through model calls, mix people in one artifact, and can say deleted data out loud. We cover that layer and measure it.
- "What about model weights?" – Out of scope; erasure here covers history, memory, caches, embeddings and traces.
- "Are your baselines strawmen?" – Show exactly what M2 deletes; it is what a careful team does without lineage.
- "How does this scale?" – Lineage is written per artifact at write time; the graph query is per subject; Meta runs the same pattern at billions of edges.

---

## 10. Kickoff prompt for Claude Code

> Read RESIDUE_PLAN.md fully before doing anything. We are building this at a hackathon in 5.5 hours, starting from an empty repo. Follow section 0 (rules) strictly. Work through section 7 in order, one block at a time: tell me what you'll build, build it, run it, and show me the result before moving on. Keep code simple and runnable. If something in the plan is unclear or blocked (Neo4j, Chroma delete behavior, API errors), tell me and propose the fallback listed in the plan. Never invent benchmark numbers.
