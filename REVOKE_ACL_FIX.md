# REVOKE + ACL-aware cache read

> **Status (after merging Block 3):** `revoke()` was removed as a duplicate of `PrivacyOpsAgent.handle()` for REVOKE
> tickets; the read-time cache check is kept but opt-in (`check_cache_acl=True`) for benchmark fairness.
> See README.md, "Review notes", items 4 and 5.

Why this patch exists, what it changes, and how to test it.

Applies on top of `fix/acl-inheritance`. The patch is `revoke-cache-acl.patch`:

```sh
git checkout fix/acl-inheritance
git apply revoke-cache-acl.patch
```

It touches only `residue/privacy_ops.py` and `residue/support_agent.py` — neither is
modified by Flame's branch, so the two patches do not overlap.

---

## The problem: Residue serves revoked data

The demo's revocation scene is supposed to prove Residue does what M1/M2 cannot:

> rep_a has access to ACC-7 → asks "Summarize account ACC-7" → REVOKE(rep_a, ACC-7) →
> rep_a asks the same question → **Residue refuses to serve the cached answer.**

Two independent gaps in the current code make that claim false. `fix/acl-inheritance`
fixes one prerequisite (the *graph metadata*); this patch fixes the two *runtime*
gaps. All three are needed for the scene to actually hold.

### Gap 1 — the response cache bypasses the ACL check entirely

The Support Agent has two read paths, and only one of them checks access:

- `lookup_customer` (the tool) checks `rep_account_access` before returning a record.
  This path is correct.
- `ask()` checks the response cache **first** and returns a hit without any access
  check:

  ```python
  cached = stores.db().execute(
      "SELECT answer FROM response_cache WHERE question_hash=? AND principal=?",
      (qhash, self.principal),
  ).fetchone()
  if cached:
      return cached["answer"]
  ```

  The cache is keyed only by `(question_hash, principal)`. It never consults the
  account the answer was derived from, or whether the principal still has access.
  So after `REVOKE(rep_a, ACC-7)`, rep_a asking the ACC-7 question again hits the
  cache and is handed the full summary — `lookup_customer` is never called, so the
  ACL check never runs.

  This is exactly the class of bug the project is about: you fix/revoke in the obvious
  place, and a copy in a less-obvious store keeps serving. Here the "less-obvious
  store" is inside Residue's own agent.

### Gap 2 — there is no `REVOKE()` at all

`privacy_ops.py` only implements `ERASE`. There is no `revoke(principal, account)`, so
nothing ever removes the access row, drops the graph `CAN_READ` edge, or invalidates
cached answers when a rep loses an account. The revocation trigger in the demo has
nothing to call.

### Why Flame's branch alone is not enough

Flame correctly fixed that derived artifacts didn't inherit **account** ACLs from their
parents (an answer saying "Jane's order" got a subject edge but no `ACC-1` account
label), so a graph-query-by-account revocation would miss them. That is a necessary
prerequisite — but it only fixes the *metadata*. The runtime read path still returns the
cache without checking, and there is still no `revoke()`. On top of Flame's branch, the
revocation scene still serves the cached summary.

---

## What the patch does

### 1. `revoke(principal, account)` in `residue/privacy_ops.py`

- Removes the real `rep_account_access` row, so `lookup_customer` (and the new cache
  check below) both re-check against reality.
- Drops the `(Principal)-[:CAN_READ]->(Account)` edge from the graph.
- Finds every artifact whose `acl` includes the account, and deletes the **revoked
  principal's** cached answers derived from it (leaving other reps' cache intact — they
  may still have access).

### 2. ACL-aware cache read in `residue/support_agent.py`

`ask()` now resolves the cached artifact's `acl` from the graph and, on a hit, verifies
the caller still has `CAN_READ` on **every** account in it (`_can_read_cached`). If the
caller has lost access to any of them, the entry is deleted and a fresh, access-checked
answer is generated.

This is the self-healing half: even if some future revoke path forgets to invalidate,
the cache read stops trusting answers for any account the caller can no longer read.

### Design notes

- **No ACL label on a cache entry** → servable. The entry isn't linked to an account,
  and the cache key already scopes it by principal. (A reviewer may prefer to treat an
  unlabeled entry as restricted; say which in the pitch.)
- **`acl` is a list; a reader needs access to every account in it** (intersection, most
  restrictive), matching `RESIDUE_PLAN.md` §4.2. The check requires `count == len(accounts)`.
- Revoke invalidates only the **revoked principal's** cache entries for that account, so
  other reps who still have access aren't affected.

---

## How to test

With Neo4j up and a seeded world (`python build_world.py`):

1. Confirm a cache entry exists for rep_a about ACC-7 (as `build_world.py` already does):
   `SELECT principal, question_hash FROM response_cache WHERE aid=?` with the ACC-7 cache aid.
2. `privacy_ops.revoke("rep_a", "ACC-7")` — expect `cache_entries_invalidated` to include
   that entry.
3. Ask rep_a "Summarize account ACC-7" again via `SupportAgent("rep_a").ask(...)` — it must
   NOT return the cached answer. Either `lookup_customer` is blocked (access denied) or the
   answer is regenerated without the revoked account's data.

A quick end-to-end check of the self-healing path (defense in depth): **without** calling
`revoke`, delete rep_a's `rep_account_access` row for ACC-7 directly, then ask the cached
question — `_can_read_cached` should detect the missing access and drop/skip the entry.

---

## Coverage

- **Revocation trigger**: `REVOKE(principal, account)` (plan §4.3).
- **re_ACL on cached answers**: invalidates cached summaries derived from the revoked
  account (plan §4.3 `re_acl` action).
- **Revoked-access-still-served metric**: the demo's M1/M2 failure mode, now one Residue
  does not reproduce.
