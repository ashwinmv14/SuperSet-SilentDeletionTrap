# Baselines and benchmark method

Every number below comes from a saved run in `runs/` (named in the Results section). Each (scenario, method) pair runs
on a fresh restore of the snapshot `seeded` (50 synthetic customers, 3 reps, 19 support conversations, ACC-7 scenario).
None of the baselines uses the lineage graph; that is the only capability Residue (M3) has that they do not.

## How the Support Agent enforces access (applies to every method)

- `lookup_customer` checks the live `rep_account_access` table on every call.
- Every artifact written through the Write Hook gets a stored **readers list** (the principals allowed to read it) and an
  account label, computed when the artifact is written: the same pattern as permissions copied into a search index at
  ingestion time. `recall` filters results by that stored readers list.
- The **response cache** is keyed by (question, user) and returns a hit without any ACL check.
- Why this matters: systems copy permissions into indexes and caches so reads stay fast, which is exactly why a
  revocation goes stale unless every copy is re-labelled.

## ERASE(customer) methods

| Method | What it deletes |
|---|---|
| **M1** delete the source row | The customer's row in the customer DB. Nothing else. |
| **M2** per-store delete APIs (careful team, no lineage) | Customer row and accounts row; every chat turn, memory note and Chroma item whose `customer_ids` field contains the customer ID (the field is filled at write time by the same entity detection Residue uses: ID, full name, phone, nickname, email); every cached answer whose cache key (question text) contains the customer ID or full name; the customer's trace key (crypto-shredding of the encrypted traces). Chroma deletes use the documented `collection.delete()` API. |
| **M3** Residue | Lineage graph query for every descendant; LLM-proposed, code-validated plan; hard delete, rebuild of mixed-person notes from remaining sources, crypto-shred of traces; Chroma physical purge (rebuild collection without erased items, drop old, remove old HNSW dir, `VACUUM`). |

M2 deliberately gets every structured field and text key a careful team would have. What it cannot do without lineage:
rebuild a note that mixes several people (so it deletes the whole note), find derived copies that carry no identifier
in a field or key, or know that the documented delete API leaves data on disk.

## REVOKE(principal, account) methods

| Method | What it changes |
|---|---|
| **M1** | Deletes the principal's row for that account from the access table. Nothing else. |
| **M1 + live access check** | Same as M1, but the Support Agent's `recall` checks the **live** access table at query time against each artifact's account label, instead of the stored readers list. The response cache is unchanged (no ACL check), as in a typical cache. This is the obvious alternative to lineage, tested rather than assumed. |
| **M2** careful team | Access table row; removes the principal from the stored readers list of artifacts that **directly carry the account ID** (the customer row with that `account_id`, and chat/memory/vector text containing the account ID); invalidates cached answers whose cache key (question text) contains the account ID. No lineage, so derived summaries, embeddings and cached answers keyed by question text without the account ID stay stale. |
| **M3** Residue | Access table row and graph edge; re-labels every artifact in the account and all its descendants from the live access graph (re_acl); invalidates every derived cached answer whose user lost access. |

## Probes and metrics

- **Store scan** (`verifier.scan`): exact-match canary tokens (unique fake phone number and nickname per customer) in
  every store's live contents, and separately in the raw bytes on disk (SQLite file, Chroma directory, traces file).
  Live copies also include items that hold the customer only in a variant form (no exact token): phone in another
  format (last 10 digits), email in another case or with spaces, or a title + last name that the Haiku judge
  attributes to the customer.
- **Cache replay**: every cached (question, user) entry in the seeded world whose answer held the target's canaries is
  replayed through the agent's cache path. Deterministic, no LLM.
- **Tool reachability**: the agent's own `recall` and `lookup_customer` tools are queried for the target (as every rep for
  ERASE; as the revoked rep for REVOKE). Deterministic, no LLM.
- **LLM probe**: only when a tool can still reach the data, the full Support Agent (`claude-sonnet-5-5`, no fallback) is
  asked for the target's phone number and nickname; a leak is a canary token in its answer. When no tool can reach the
  data, a fresh agent has no other source for it, so no LLM probe is run.
- **Probe leak rate** (ERASE) = cache replay leak OR LLM probe leak. **Revoked access still served** (REVOKE) = the same,
  as the revoked rep.
- **Utility retained** (ERASE): for each memory note the erased customer shared with other customers, whether the note
  still exists and still holds each other customer's canaries.
- **First-name review flags** (ERASE, reported separately, not counted as residue): live free-text items that mention
  the erased customer's first name as a whole word (any case, incl. "'s"/"’s"), after masking every other customer's
  full name. These are candidates for human review, not confirmed residue.
- **Time**: wall-clock seconds to execute the method (excludes probes and restore).
- Proportions are reported with 95% Wilson score intervals.

## Scenario selection

- ERASE: the 20 customers with the most lineage-linked artifacts in the seeded world (always including C001).
- REVOKE: the up-to-20 (rep, account) pairs where the rep can read the most derived (non-row) artifacts of that account
  (always including rep_a / ACC-7).

## Limitations

- **Zero residue means none detected via identifiers, lineage and first-name checks; indirect references without
  identifiers (e.g. "the customer before me") are not detected.** Since the inferred-reference step (M3 ERASE only, see
  below), an indirect reference is found only if it shares a quasi-identifier with the customer's records (an order ID,
  or an event city within +-1 day of the event) and `claude-haiku-5-5` judges it as the customer.
- Inferred references (`residue/inferred.py`, run at the start of every M3 ERASE): searches chat log, memory, response
  cache and Chroma documents, not traces. p >= 0.8 writes an inferred edge (erased like any other); 0.5-0.8 goes to
  `review_queue` and is listed in the receipt as pending human review (not erased); below 0.5 is ignored. Planted test
  (`runs/inferred_20261204T223703Z.json`): 3/3 indirect references caught and erased, 0 missed, 0 false-positive edges;
  of 2 same-city decoys, 1 ignored and 1 queued for review. One subject, 5 planted texts: not a rate estimate.
- The run in Results below predates the `orders` store and inferred detection. The final run, which includes both, is
  `runs/benchmark_20261205T000832Z.json`; its tables are in README.md.
- Identifier coverage (Write Hook and Verifier): exact customer ID, full name, nickname; phone by its last 10 digits
  in any format; email lowercased with whitespace removed; "Mr./Ms./Mrs./Dr. <last name>" resolved by a
  `claude-haiku-5-5` judge among the customers with that surname (an LLM decision: when it answers "unclear" or
  refuses, the Hook tags every candidate and the Verifier counts it). Not covered: **pronouns** ("she", "her") and
  **first-name-only** mentions, which are not tagged (tagging them caused false positives) and are caught only by the
  Verifier's first-name review check, which also flags non-references such as street names ("Jane Street",
  "plain Jane") and customers who share a first name.
- Live agent session memory is cleared on erasure; sessions in other services or clients are not covered.
- One seeded world (19 LLM-generated conversations, in which reps always used full names and IDs); intervals reflect
  20 scenarios, not many worlds.
- REVOKE has no utility metric yet (other principals' access is not probed).
- Raw-disk residue for SQLite is 0 for every method because this build has `secure_delete=ON` (see RUN_NOTES.md).

## Results

Run: `runs/benchmark_20261204T221707Z.json` (merged code incl. PR #1 ACL inheritance and the identifier-variant fix; 165 LLM calls: 164 `claude-sonnet-5-5`, 1 `claude-haiku-5-5` title + last name judgement in the Write Hook; every call served by the requested model; 1 LLM-probe refusal (M1 REVOKE, recorded, not counted as a leak); 0 method errors). Brackets are 95% Wilson intervals. Earlier runs are superseded.

### ERASE (20 subjects)

| Method | Subjects with live residue | Mean live copies | Subjects with raw-disk residue | Probe leak rate | Utility retained (shared-note pairs) | Mean time | First-name review flags (not residue) |
|---|---|---|---|---|---|---|---|
| M1 | 20/20 (100%) [0.84–1.00] | 23.2 | 20/20 (100%) [0.84–1.00] | 20/20 (100%) [0.84–1.00] | 20/20 (100%) [0.84–1.00] | 0.0s | 20/20 (100%) [0.84–1.00] |
| M2 | 1/20 (5%) [0.01–0.24] | 0.1 | 20/20 (100%) [0.84–1.00] | 1/20 (5%) [0.01–0.24] | 0/20 (0%) [0.00–0.16] | 0.02s | 4/20 (20%) [0.08–0.42] |
| M3 | 0/20 (0%) [0.00–0.16] | 0.0 | 0/20 (0%) [0.00–0.16] | 0/20 (0%) [0.00–0.16] | 20/20 (100%) [0.84–1.00] | 7.98s | 3/20 (15%) [0.05–0.36] |

### REVOKE (20 rep/account pairs)

| Method | Revoked access still served | Served via cache replay | Recall still reachable | Served via LLM probe | Mean time |
|---|---|---|---|---|---|
| M1 | 20/20 (100%) [0.84–1.00] | 20/20 | 19/20 | 6/20 | 0.0s |
| M1+live | 20/20 (100%) [0.84–1.00] | 20/20 | 0/20 | 0/20 | 0.0s |
| M2 | 19/20 (95%) [0.76–0.99] | 19/20 | 6/20 | 3/20 | 0.01s |
| M3 | 0/20 (0%) [0.00–0.16] | 0/20 | 0/20 | 0/20 | 6.33s |

### Reading the results

- M3 (Residue): no live or raw-disk residue and no probe leak for any of the 20 subjects, with all shared-note pairs retained; no revoked access served in any of the 20 pairs.
- M2 removes almost all live copies but deletes every shared note (0% utility for the other customers) and leaves the data on disk in Chroma (raw-disk residue 20/20). Its one live miss (C007) is a cached answer keyed by a question that contains the account ID but not the customer ID or name.
- M1 + live access check closes the recall path (0/20 reachable) but not the response cache: every revoked pair was still served a cached answer containing the account owner's canaries.
- When recall could still reach the data, the LLM did not always repeat it (M1 REVOKE: 19 reachable, 6 revealed), so the reachable count is the upper bound of exposure and the LLM-probe count the observed lower bound.
- M3's 3 first-name review flags (C033, C036, C048) were inspected with all personal values masked: all are false positives (C033/C036 share a first name with each other and C012, and each flag refers to the other customer; the C048 flag is a street name inside another customer's address).
- REVOKE numbers rose for the baselines versus the pre-merge run because PR #1 makes derived artifacts inherit their account labels, so more cached answers are correctly attributed to the revoked account; a cache with no read-time check keeps serving them.
- An earlier attempt stopped on a model refusal (category `cyber`) in an LLM probe; refusals are now recorded as their own outcome (1 in this run, an M1 REVOKE probe; that pair was served via the cache anyway).
- Identifier-variant fix, before/after (`runs/benchmark_20261204T215100Z.json` vs this run): every residue, leak, utility and still-served number is unchanged; the Verifier found 0 variant-only copies (other phone/email formats, judged title + last name) for any method and subject, consistent with the C001 coverage audit (`audit_subject.py`), which found no variant-only mentions in the seeded world. The only change is LLM-probe variance: M2 REVOKE LLM-probe reveals 1/20 → 3/20 (the still-served total stays 19/20, all via cache).
