# Run notes

All results are measured on **macOS with the settings below**. Deletion residue depends on these settings,
so results may differ on other platforms (e.g. Linux builds of SQLite without `SECURE_DELETE`).

## Environment (measured 2026-12-04)

| Item | Value |
|---|---|
| OS | macOS 26.6.2 (arm64) |
| Python | 3.13.5 (miniconda), venv in `.venv` |
| SQLite (Python `sqlite3`, used for `data/residue.db`) | 3.50.2 |
| `PRAGMA secure_delete` on `residue.db` | **1 (ON)**, compiled in (`PRAGMA compile_options` lists `SECURE_DELETE`) |
| `PRAGMA journal_mode` on `residue.db` | `delete` |
| chromadb | 1.5.9 (uses its own SQLite inside `chroma.sqlite3`; its `secure_delete` setting was not measured) |
| Support Agent model | `claude-sonnet-5-5`, no fallbacks; served model is logged per call |

Consequence: with `secure_delete=1`, SQLite overwrites deleted rows with zeros, so the raw-byte scan of
`residue.db` finds 0 copies after a row delete. On a build without it, deleted rows can survive in free pages.

## Chroma on-disk residue (investigated in Block 0, **chromadb 1.5.9**, PersistentClient, local)

Setup: 50 documents in a local Chroma collection, one containing a unique test marker; after each step every file
in the persist dir was byte-scanned and every table/column of `chroma.sqlite3` was queried.

| Step | Result |
|---|---|
| `collection.delete(ids=[...])` | Marker gone from metadata/FTS tables; **remains** in `embeddings_queue.metadata` (write-ahead log) |
| + SQLite `VACUUM` | **Remains** (live WAL row) |
| + `chroma vacuum --path ... --force` (Chroma CLI) | **Remains** ("reduced by 0.0B"; 51 WAL rows unchanged) |
| + 1,200 further adds (crosses `sync_threshold`=1000, triggers WAL purge) | WAL row purged (queue 51 -> 1 rows), but bytes **remain** in free pages |
| + SQLite `VACUUM` after the purge | **0 bytes remain** |
| `delete_collection()` + SQLite `VACUUM` (separate test) | **0 bytes remain** |

Conclusion (chromadb 1.5.9): only *WAL purge followed by SQLite `VACUUM`* (or dropping the collection and `VACUUM`) removed the data.
`VACUUM` alone and `chroma vacuum` alone did not.

Skeleton run (Block 1): after ERASE, the subject's canaries had 22 raw-byte hits in `chroma.sqlite3`; 5 are in live
`embeddings_queue` rows, the other 17 are in no live table (free pages). Not yet fixed; wiring the cleanup is Block 3.

Block 3 (chromadb 1.5.9): `client.delete_collection()` did **not** remove the dropped collection's HNSW segment
directory from disk (it holds the vectors); Residue's purge removes it itself, then runs `VACUUM`. After ERASE(C001) with
the collection-rebuild purge: 0 raw-byte canary hits in the Chroma dir (was 22 with API delete only).

## Fixes

- Block 2 bug: the Write Hook tagged customers by unique first name, which falsely tagged the ACC-7 owner on 2 unrelated
  memory notes (1 of them a single-customer note, making 11 "mixed" notes from 10 mixed conversations); fixed by tagging
  only on customer ID, full name, phone, nickname, email and graph parent links, then rebuilding and re-snapshotting the world.

- Block 4: a benchmark LLM probe got `stop_reason=refusal` (category `cyber`) from claude-sonnet-5-5; with no fallback the run stopped visibly. Refusals are now recorded per probe as `llm_refused` and reported in the summary; the benchmark was re-run in full.
- Identifier variants: the Write Hook and the Verifier missed phones in other formats, emails with different case or spaces around '@', and "Ms. <last name>". Both now match phones by their last 10 digits and emails lowercased with whitespace removed; title + last name is resolved by a `claude-haiku-5-5` judge (`residue/judge.py`, no fallback, served model logged). Tests: `tests/test_identifier_variants.py`. The C001 coverage audit (`audit_subject.py`) found no variant-only mentions in the seeded world before or after the fix, so the snapshot needed no re-tagging.
- Inferred references: MENTIONED_IN edges now carry `method` (identifier / lineage / inferred) and `confidence`;
  `migrate_inferred.py` backfilled the seeded world (338 identifier, 20 lineage, all 1.0), added a synthetic `orders`
  store (2 events per customer) and kept the old snapshot as `seeded_pre_inferred`. Snapshots now keep relationship
  properties; restore digest matches. Planted evaluation: `inferred_demo.py`.

## Output policy

`runs/*.json`, `runs/*.log`, `RUN_NOTES.md` and printed demo output contain only counts, content hashes, HMAC subject
IDs and artifact IDs. `residue/runlog.py` refuses to write any line containing a customer's canary token, name, email or
address, and `verifier.scan_own_outputs()` byte-scans `runs/`, `RUN_NOTES.md` and all `*.log` files for the same values.
Personal data exists only in `data/` (the stores and the synthetic canary fixture), which is gitignored.

## Final benchmark (Block 8): one M3 raw-disk hit, not reproduced

- Run: `runs/benchmark_20261205T000832Z.json`. M3 ERASE raw-disk residue 1/20: C050, 4 byte matches in the Chroma dir, 0 live copies.
- In the same run, C050's M1 Chroma raw count was 30. A clean restore gives 28 (M1 does not touch Chroma). The world
  held 2 extra copies before any method ran, which points at state left over in the long-running process across restores.
- Replays on the benchmark world, with C050 only, using `benchmark.run_erase`:
  - M3 alone: Chroma raw 0.
  - M1→M2→M3 twice: M1 28, M2 28, M3 0 each time.
- Cause not identified; code unchanged (freeze). A suspect is a Chroma handle outliving `stores.close()` across
  `snapshot.restore`; not verified.
