# SuperSet-SilentDeletionTrap

**Residue**: proving that privacy agents actually forget. Design: [RESIDUE_PLAN.md](RESIDUE_PLAN.md).
Measured environment and findings: [RUN_NOTES.md](RUN_NOTES.md).

---

## Review notes: `fix/acl-inheritance` merged with Block 3

Reviewed against `main` at `6d3a64f` (Block 3: Privacy Ops Agent, rebuild, vector purge, revocation).
Regression tests: [`tests/test_lineage_acl.py`](tests/test_lineage_acl.py) (8 checks, needs a throwaway Neo4j; see the file header).

### Fixed in this branch

**1. Derived artifacts did not inherit account ACLs** (`residue/hook.py`, `write()`)
A derived artifact inherited its parents' *subjects* but its `acl` came only from customers named directly in its
own text. An answer saying "Jane's order..." (first name only) was linked to Jane but had no `ACC-1` label, no
`Account-[:CONTAINS]` edge, and (after Block 3) a `readers` label that let everyone read it. `REVOKE(rep, ACC-1)`
starts from `CONTAINS` edges, so it never found that artifact, and ACL-filtered recall would serve it.
Fix: `_parent_lineage()` returns parents' subjects **and** accounts in one query; `acl` = own accounts ∪ parents'
accounts (most restrictive, per RESIDUE_PLAN.md §4.2). `readers` follows automatically.

**2. Merge would have crashed at the first rebuild** (`residue/hook.py`, `rewrite()`)
Block 3's `rewrite()` called `_parent_subjects()`, which fix #1 renamed. Git merged `hook.py` without a conflict,
so this would have surfaced as a `NameError` during the "Lee's note is rebuilt" demo moment. `rewrite()` now
uses `_parent_lineage()`, so rebuilt notes follow the same inheritance rule as `write()`.

**3. Backfill for existing snapshots** (`migrate_acl.py`, new)
Applies fix #1 to an already-built world without re-running any LLM conversation: propagates `acl` down
`DERIVED_INTO` to a fixed point, adds missing `CONTAINS` edges, and recomputes `readers` (Block 3) for every
changed artifact. Idempotent. Run on the Mac that owns the data: `python migrate_acl.py seeded`.

**4. Duplicate REVOKE removed** (`residue/privacy_ops.py`)
The standalone `revoke()` from `REVOKE_ACL_FIX.md` duplicated what `PrivacyOpsAgent.handle()` already does for a
REVOKE ticket in Block 3 (ACL row, `CAN_READ` edge, `readers` refresh, cache invalidation). Use the ticket path:
`PrivacyOpsAgent().handle(parse_ticket("ACCESS-002: revoke rep_a from account ACC-7"))`.

**5. Read-time cache ACL check is now opt-in** (`residue/support_agent.py`)
The check from `REVOKE_ACL_FIX.md` is correct engineering, but it lives in the Support Agent, and **all three
benchmark methods (M1, M2, Residue) run against that same agent**. Enabled by default, it would stop M1
("update the ACL table only") from serving the revoked cached summary too, and the revocation comparison would
show no difference. Residue already invalidates the stale entry at revoke time (`_re_acl`). The check is kept
behind `SupportAgent(principal, check_cache_acl=True)` for defense in depth outside the benchmark.
If you turn it on for a demo, say so, and don't count it as part of Residue's benchmark result.

**6. Rebuilt notes lost their shared context** (`residue/privacy_ops.py`, `_rebuild()`)
A rebuild used only parents that do not mention the erased subject. The chat turn carrying the shared context
("Shipping delays to Austin affected Jane and Lee") names Jane, so it was excluded, and Lee's rebuilt note was
regenerated from his DB row alone: the incident disappeared, which hurts the utility metric and the demo claim
"Lee's note rebuilt and still correct". Now the original note is also given to the model with the erased
subject's identifiers **deterministically redacted** to `[removed]`, and the prompt says to keep shared context
and other customers' facts only.
Trade-off: redaction removes known identifiers, not every free-text detail about the erased person; the prompt
and the leak check below are the second line. Say this if a judge asks.

**7. Leak check missed the first name; substring matching gave false positives** (`residue/privacy_ops.py`)
The post-rebuild check looked for the full name, not "Jane" alone. It now also checks first/last name tokens
(`name_parts()`) and the literal `[removed]`. Both redaction and the check use whole-token matching, so "Doe" does
not match "Doesn't". Any hit still falls back to `hard_delete` (safe). Known cost: if a remaining customer shares
the erased customer's first or last name, the note falls back to hard delete instead of rebuild.

### Still open (not changed here)

- **Recall has no relevance cutoff** (`support_agent.py`, `_recall`). It returns the top 3 *readable* hits out of
  10 regardless of similarity, and every hit becomes a lineage parent of the answer. Conservative (the model did see
  those notes) but taint spreads: ERASE(Jane) will reach answers about unrelated customers, rebuilds become common,
  utility drops. Add a distance threshold, calibrated on the seeded world before freezing numbers. Mention the choice
  in the pitch either way.
- **Prove crypto-shredding** (Verifier, Block 4). After `keys.destroy()`, check that the destroyed key's bytes are
  absent from `residue.db` and every other file. Needs the key fingerprint captured before the shred.
  SQLite `secure_delete` is ON on both the Mac (RUN_NOTES) and the Linux travel laptop (SQLite 3.54.1, checked).
- **Receipts are hashed, not signed** (`_receipt`). RESIDUE_PLAN.md §4.4 calls for Ed25519; Block 4.
- **Not run end to end here.** The tests cover graph/ACL/rewrite/redaction/cache logic against real Neo4j 5 with
  Chroma and the LLM stubbed. `build_world.py` and `block3_demo.py` need the API key and Chroma; run them on the Mac
  after `migrate_acl.py seeded` (or a fresh `build_world.py`).
