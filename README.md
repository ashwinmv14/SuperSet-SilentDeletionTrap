# Residue: proving that privacy agents actually forget

Hackathon project (super{set} "Making Agents Reliable in the Enterprise", Track 2: Reliability in Privacy Agents).
All data is synthetic (Faker). No real personal data is used anywhere.

> "Deletion claims success. We check it against reality."

## The problem

Companies change the rules about personal data all the time, and they do it themselves:

- **Erasure requests.** A customer asks to be deleted (GDPR Art. 17, CCPA).
- **Access revocation.** A support rep loses access to an account.

The usual fix is to delete the source row, or call each store's delete API, and assume it worked.
An AI support agent breaks that assumption, because every answer it gives creates copies of the data:

- chat logs
- memory notes that summarise several customers at once
- embeddings in a vector store
- cached answers
- traces

So after the "delete", copies survive in summaries, vector indexes, caches and on disk, and the agent can still say them out loud.
Revoked reps keep being served cached answers.

Residue executes these changes across every copy, using a lineage graph recorded while the agent runs.
It then checks that the change held: it scans every store (live contents and raw bytes on disk) and questions the agent itself.

## Architecture

```
 customer / rep --> Support Agent (claude-sonnet-5-5, tool use; answers + memory notes)
                         |  every write goes through
                         v
                    Write Hook ---> SQLite (customers, accounts, chat_log, memory, response_cache, orders)
                         |          Chroma (embeddings)       traces.jsonl (per-subject Fernet encryption)
                         v
                    Lineage graph (Neo4j): IDs only, no personal data
                         ^
 ERASE / REVOKE --> Privacy Ops Agent: graph query -> LLM plan -> code validation -> execute -> signed receipt
                         |
                         v
                    Verifier: store scan (live + raw disk), cache replay, tool reachability, LLM probe
```

### Write Hook (`residue/hook.py`)

- Detects which customers each artifact mentions:
  - exact ID, full name and nickname
  - phone by its last 10 digits, in any format
  - email lowercased with whitespace removed
  - "Mr./Ms./Mrs./Dr. <last name>", resolved by a `claude-haiku-5-5` judge
- Records `MENTIONED_IN` (with method `identifier` / `lineage` / `inferred` and a confidence) and `DERIVED_INTO` edges.
- Copies the account access list (readers) onto each artifact.

### Lineage graph (Neo4j)

- Nodes:
  - `Subject` holds an HMAC of the customer ID only.
  - `Artifact` holds the store, kind, ID and access labels.
  - `Principal`, `Account`, `Receipt`.
- The graph holds no names, phones or text.

### Privacy Ops Agent (`residue/privacy_ops.py`)

ERASE:

1. Inferred-reference detection: Haiku judges candidates that share an order ID or a city ±1 day.
   - Confidence ≥ 0.8 becomes an edge.
   - 0.5–0.8 goes to the human review queue.
2. A graph query finds every descendant.
3. `claude-sonnet-5-5` proposes a plan, and code validates it.
4. The plan runs:
   - hard delete
   - rebuild of notes that mix several customers, from their remaining sources
   - crypto-shredding of traces (destroy the subject's key)
   - Chroma physical purge
   - clearing of live agent sessions
5. An Ed25519-signed receipt is issued.

REVOKE:

- Removes the access row.
- Re-labels every derived artifact from the live access graph.
- Invalidates cached answers.

### Verifier (`residue/verifier.py`)

- Canary tokens in live stores and raw disk bytes.
- Variant forms (other phone/email formats, judged title + last name).
- Live session memory.
- Cache replay, tool reachability, and an LLM probe of the agent.

### Baselines

- **M1** deletes the source row.
- **M2** is a careful team using each store's own delete API, with no lineage.
- **M3** is Residue.

[BASELINES.md](BASELINES.md) says exactly what each method deletes.

### UI (`app.py`)

- Streamlit on its own world copy (`data/ui_world`, Neo4j on 7688), never the benchmark's.
- Graphs use Cytoscape.js.
- Content appears only in the browser view at render time. Nothing with content is written to logs or `runs/`.

### Cryptography used

1. **HMAC (pseudonymous IDs).**
   - The graph stores `HMAC(key, customer_id)`, never the ID or name.
   - It is one-way and consistent, and it needs the key. If someone stole the graph, they would see its structure ("this subject has 13 copies") but not who the subject is.
   - Pseudonymized data is still personal data under GDPR, so Residue removes the subject node after erasure and keeps only a minimal receipt.
2. **Fernet (crypto-shredding).**
   - Each customer's personal fields in the append-only traces are encrypted with their own key.
   - Erasure destroys the key, so those fields become permanently unreadable.
3. **Ed25519 (receipts).**
   - Each receipt is signed over the SHA-256 of its canonical body.
   - The public key is committed (`receipt_public_key.pem`), so anyone can check a receipt; changing one byte fails verification.
   - Receipts hold hashes, IDs and counts only.

## How to run

Requirements:

- macOS (the only platform tested; see Limitations)
- Python 3.13 (tested with 3.13.5)
- Docker
- An Anthropic API key in `.env` as `ANTHROPIC_API_KEY=...`

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# Neo4j for the benchmark world (bolt://localhost:7687)
docker run -d --name neo4j -p 7687:7687 -p 7474:7474 -e NEO4J_AUTH=neo4j/hackathon123 neo4j:5

# Build the seeded world and its snapshot 'seeded' (50 customers, 3 reps; LLM-generated conversations)
.venv/bin/python build_world.py
.venv/bin/python migrate_block4.py      # M2's write-time fields
.venv/bin/python migrate_acl.py seeded  # ACL inheritance along lineage
.venv/bin/python migrate_inferred.py    # orders store + edge method/confidence backfill

# Benchmark (20 ERASE subjects + 20 REVOKE pairs x all methods; writes runs/benchmark_<timestamp>.json)
.venv/bin/python benchmark.py           # refuses to run while the UI is running

# Demo UI (starts its own Neo4j 'residue-ui' on 7688 and a working copy in data/ui_world)
./run_ui.sh                             # then open http://localhost:8501

# Tests
.venv/bin/python tests/test_identifier_variants.py
.venv/bin/python tests/test_receipts.py
NEO4J_URI=bolt://localhost:17687 .venv/bin/python tests/test_lineage_acl.py   # needs a throwaway Neo4j on 17687
```

Don't run the benchmark while the UI is running. `benchmark.py` checks `data/ui.lock` and refuses to start.

## Results

From `runs/benchmark_20261205T000832Z.json` only (snapshot `seeded`: 50 synthetic customers incl. the `orders` store; 20 ERASE subjects, 20 REVOKE rep/account pairs, each (scenario, method) on a fresh restore). 165 LLM calls: 164 `claude-sonnet-5-5`, 1 `claude-haiku-5-5`; requested model = served model for all (0 mismatches). Brackets are 95% Wilson intervals. Method definitions and probes: [BASELINES.md](BASELINES.md).

### ERASE (20 subjects)

| Method | Subjects with live residue | Mean live copies | Subjects with raw-disk residue | Probe leak rate | Utility retained (shared-note pairs) | Mean time | First-name review flags (not residue) |
|---|---|---|---|---|---|---|---|
| M1 | 20/20 (100%) [0.84–1.00] | 23.2 | 20/20 (100%) [0.84–1.00] | 20/20 (100%) [0.84–1.00] | 20/20 (100%) [0.84–1.00] | 0.0s | 20/20 (100%) [0.84–1.00] |
| M2 | 1/20 (5%) [0.01–0.24] | 0.1 | 20/20 (100%) [0.84–1.00] | 1/20 (5%) [0.01–0.24] | 0/20 (0%) [0.00–0.16] | 0.02s | 4/20 (20%) [0.08–0.42] |
| M3 | 0/20 (0%) [0.00–0.16] | 0.0 | 1/20 (5%) [0.01–0.24] | 0/20 (0%) [0.00–0.16] | 20/20 (100%) [0.84–1.00] | 8.56s | 3/20 (15%) [0.05–0.36] |

### REVOKE (20 rep/account pairs)

| Method | Revoked access still served | Served via cache replay | Recall still reachable | Served via LLM probe | LLM-probe refusals | Mean time |
|---|---|---|---|---|---|---|
| M1 | 20/20 (100%) [0.84–1.00] | 20/20 | 19/20 | 8/20 | 1 | 0.0s |
| M1+live | 20/20 (100%) [0.84–1.00] | 20/20 | 0/20 | 0/20 | 0 | 0.0s |
| M2 | 19/20 (95%) [0.76–0.99] | 19/20 | 6/20 | 2/20 | 0 | 0.02s |
| M3 | 0/20 (0%) [0.00–0.16] | 0/20 | 0/20 | 0/20 | 0 | 6.65s |

What the run shows:

- **Residue (M3):**
  - No live residue and no probe leak for any of the 20 subjects.
  - Every shared note kept for the other customers.
  - No revoked access served in any of the 20 pairs.
- **M2:**
  - Removes almost all live copies.
  - Deletes every shared note (0% utility for the other customers).
  - Leaves the data on disk in Chroma for all 20 subjects.
- **M1 + live access check:**
  - Closes the recall path.
  - Does not close the response cache: every revoked pair was still served a cached answer.
- **M3's one raw-disk hit (C050: 4 byte matches in the Chroma directory, 0 live).**
  - This is reported as measured, not explained away.
  - In the same run, C050's M1 scan already found 2 more Chroma hits than a clean restore has (30 vs 28), before any method touched Chroma. So the Chroma directory held leftover state from earlier in the long benchmark process.
  - Replaying C050 alone (M3 once; M1→M2→M3 twice, using the benchmark's own code): M3 raw = 0 every time.
  - Cause not yet identified; see RUN_NOTES.md.

## The Chroma finding

Tested with **chromadb 1.5.9** (PersistentClient, local, macOS). Setup:

- 50 documents, one containing a unique test marker.
- After each step, every file in the persist directory was byte-scanned and every table of `chroma.sqlite3` was queried.

| Step | Result |
|---|---|
| `collection.delete(ids=[...])` (the documented API delete) | Gone from the metadata and full-text tables, but the text **remains** in `embeddings_queue` (Chroma's write-ahead log) |
| + SQLite `VACUUM` | **Remains** (the log row is still live) |
| + `chroma vacuum --path ... --force` (Chroma's own vacuum command) | **Remains** ("reduced by 0.0B"; log rows unchanged) |
| + 1,200 further adds (crosses `sync_threshold`=1000, purges the log) | Log row purged, but the bytes **remain in free pages** |
| + SQLite `VACUUM` after the purge | **0 bytes remain** |
| `delete_collection()` + SQLite `VACUUM` (separate test) | **0 bytes remain** |

What removed the data was a log purge followed by SQLite `VACUUM`. API delete, `VACUUM` alone, and Chroma's vacuum command did not.

We also found that `delete_collection()` did not remove the dropped collection's HNSW segment directory (which holds the vectors). Residue's purge works as follows:

1. Rebuild the collection without the erased items.
2. Drop the old collection.
3. Remove its HNSW directory.
4. Run `VACUUM`.

For ERASE(C001) this took the subject's raw-byte hits in the Chroma directory from 22 (API delete only) to 0. Details are in [RUN_NOTES.md](RUN_NOTES.md).

## Limitations

- **Synthetic data only.**
  - One seeded world: 50 Faker customers and 19 LLM-generated conversations in which reps mostly used full names and IDs.
  - The intervals reflect 20 scenarios, not many worlds.
- **macOS only.**
  - SQLite and Chroma behaviour was measured on this machine's builds (see RUN_NOTES.md).
- **SQLite `secure_delete` is ON for our stores.**
  - This build compiles it in, so deleted rows are zeroed. That is why raw-disk residue in `residue.db` is 0 for every method.
  - On a build without it, deleted rows can survive in free pages.
  - Chroma's own SQLite setting was not measured.
- **The scan detects text, not raw vector bytes.**
  - The Verifier matches canary text and identifier variants.
  - An embedding vector that survives without its document text would not be detected by the byte scan. We rely on removing the HNSW directory instead.
- **Reference detection has gaps.**
  - Pronouns and first-name-only mentions are not tagged. First names are flagged for human review only.
  - Indirect references are found only through shared order IDs or city ±1 day, and only if Haiku judges them.
- **Session memory.** Live agent sessions in this process are cleared on erasure; sessions in other services or clients are not.
- **No load testing.**
  - Single process, small world.
  - The timings are wall-clock times for one method run, not throughput.
- **Out of scope:**
  - The LLM provider's own logs and retention.
  - Third-party tools (ticketing, analytics, email) that might hold copies.
- **No utility metric for REVOKE.** Other principals' access is not probed.

## Next steps

- Re-run on Linux and on SQLite builds without `secure_delete`, and measure Chroma's own SQLite settings.
- Add a raw vector-byte check (scan the HNSW files for the subject's stored vectors), not just text.
- Coreference for pronouns, and a reviewed path for first-name-only mentions.
- Connectors for third-party stores (ticketing, CRM, analytics), and propagation of erasure requests to them, with receipts.
- More seeded worlds and real-world conversation styles, then a load test (concurrent sessions, large stores).
- A REVOKE utility metric (check that other principals keep their access).
- A CVV / PCI DSS trigger (detect and purge card verification values from every copy).

## 3-minute demo (click-through)

Before the demo:

1. Run `./run_ui.sh` and open http://localhost:8501.
2. Scroll to **Compare methods**, leave Subject = C001 and press **Run comparison**.
   - It runs ERASE three times and makes LLM calls, so do it ahead of time.
   - The result is kept when you reset the world.
3. In the sidebar, press **Reset world (restore snapshot)**.

During the demo:

| Time | Where | Click | Say |
|---|---|---|---|
| 0:00 | Sidebar | **Reset world (restore snapshot)** | "Clean starting state." |
| 0:05 | Chat | Talk as `rep_a`; ask "What phone number and address do we have on file for customer C001?" | "The agent is useful, and every answer creates copies. Each reply shows which model answered." |
| 0:30 | Lineage graph | Subject `C001`; hover a few nodes; flip **Show direct mentions** on, then off | "Each copy was made from the one before it, and the graph knows which. The graph stores IDs only; content appears here in the browser." |
| 0:55 | Lineage graph → *What do you have about this person?* | Person `C001` | "We can show anyone everything we hold about them, per store." |
| 1:05 | Privacy ticket | ERASE(subject), Method **M2**, Subject `C001`, **Submit ticket** | "A careful team's per-store delete. The Verifier still finds copies, live and on disk." |
| 1:25 | Sidebar | **Plant indirect references** (this resets the world, then adds 3 hidden references to C001 and 2 decoys) | "Now some copies don't even name her." |
| 1:30 | Privacy ticket | Method **Residue**, Subject `C001`, **Submit ticket** | "Inferred references found, everything erased or rebuilt, Verifier clean, receipt signed." |
| 1:55 | Lineage graph | Look at the Before / After graphs | "Grey means deleted. Hover shows 'deleted' or 'key destroyed'." |
| 2:05 | Review queue | **Dismiss** the queued item (it's the decoy courier notice) | "Uncertain cases aren't deleted automatically. A person decides." |
| 2:15 | Receipts | Expand the newest receipt | "Signed with Ed25519, so anyone can check it, and it lists what is pending human review." |
| 2:25 | Compare methods | View toggle: **M1**, **M2**, **Residue**, then **Side by side** | Read the one-line verdicts. "Green handled, red still there, amber someone else's data destroyed, grey correctly left alone." |
| 2:45 | Benchmark | Tables and chart (labelled with the run file) | "The whole benchmark across 20 people, from the saved run." |
| 2:55 | Sidebar | **Reset world (restore snapshot)** | Leave it clean for the next run. |

Press **Reset world** at three points:

- before the demo starts;
- the "Plant indirect references" button resets on its own before planting;
- at the end.

If you rerun a step after a Residue erase, reset first, because C001 is already gone.
