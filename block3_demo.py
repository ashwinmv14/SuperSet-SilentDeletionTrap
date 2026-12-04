"""Block 3: Privacy Ops Agent on fresh restores: ERASE(Jane) and REVOKE(rep_a, ACC-7).

Output policy: IDs, counts and hashes only (residue/runlog.py guards every line).
"""
import copy
import json
from collections import Counter

from residue import config, hook, privacy_ops, snapshot, stores, verifier
from residue.graph import driver
from residue.runlog import RunLog, h

JANE, LEE, ACC7_OWNER = "C001", "C002", "C007"
ERASE_TICKET = "DSR-001: erase customer C001"
REVOKE_TICKET = "ACCESS-002: revoke rep_a from account ACC-7"


def fixture():
    return json.loads(config.CANARIES_PATH.read_text())


def note_state(aid: str) -> dict:
    row = stores.db().execute("SELECT content FROM memory WHERE aid=?", (aid,)).fetchone()
    if row is None:
        return {"exists": False}
    t, fx = row[0], fixture()
    present = lambda cid: sum(x in t for x in fx[cid]["tokens"] + [fx[cid]["name"]])
    with driver().session() as s:
        n_subj = s.run("MATCH (x:Subject)-[:MENTIONED_IN]->(:Artifact {aid:$a}) RETURN count(x) AS n", a=aid).single()["n"]
    return {"exists": True, "sha": h(t), "chars": len(t), "jane_identifiers_present": present(JANE),
            "lee_identifiers_present": present(LEE), "graph_subjects": n_subj}


def run_erase(log: RunLog, record: dict):
    log.line("=" * 70 + f"\nERASE  ticket: {ERASE_TICKET}\n" + "=" * 70)
    snapshot.restore("seeded")
    log.line("  fresh restore of snapshot 'seeded'")
    ticket = privacy_ops.parse_ticket(ERASE_TICKET)
    with driver().session() as s:
        shared = s.run("MATCH (:Subject {sid:$j})-[:MENTIONED_IN]->(a:Artifact {kind:'memory_note'})"
                       "<-[:MENTIONED_IN]-(:Subject {sid:$l}) RETURN a.aid AS aid",
                       j=hook.subject_id(JANE), l=hook.subject_id(LEE)).single()["aid"]
    before = note_state(shared)
    scan_before = verifier.scan(JANE)
    arts_before = privacy_ops.affected(ticket)   # kept to re-validate a tampered plan below

    agent = privacy_ops.PrivacyOpsAgent()
    result = agent.handle(ticket)

    log.line(f"\n-- proposed plan ({len(result['plan'])} artifacts, "
             f"{dict(Counter(p['action'] for p in result['plan']))})")
    for p in sorted(result["plan"], key=lambda p: (p["action"], p["aid"])):
        log.line(f"  {p['action']:<13} {p['aid']}")
    for entry in result["log"]:
        log.line(f"  plan attempt {entry['attempt']}: valid={entry['valid']} errors={len(entry['errors'])}")

    # Show the validator rejecting a bad plan (code verifies what the LLM proposes).
    bad = copy.deepcopy(result["plan"])
    for p in bad:
        if p["aid"] == f"db_row:{JANE}":
            p["action"] = "rebuild"
        if p["aid"].startswith("trace_span:"):
            p["action"] = "hard_delete"
            break
    bad = bad[:-1] + [bad[0]]
    errors = privacy_ops.validate_plan(bad, arts_before, ticket)
    log.line(f"\n-- validator on a tampered plan: REJECTED with {len(errors)} errors, e.g.")
    for e in errors[:4]:
        log.line(f"  - {e}")

    log.line("\n-- executed")
    for r in result["rebuilds"]:
        log.line(f"  rebuild {r['aid']}: {r['result']}"
                 + (f" | parents used {r['parents_used']} | re-embedded {r['embeddings_reembedded']} "
                    f"| acl after {r['acl_after']}" if r["result"] == "rebuilt" else f" ({r['why']})"))
    log.line(f"  hard_delete: {result['hard_deleted']} artifacts")
    cs = result["crypto_shred"]
    log.line(f"  crypto_shred: key destroyed={cs['key_destroyed']}, {cs['spans']} spans, "
             f"{cs['undecryptable']}/{cs['subject_fields']} subject fields now undecryptable")
    vp = result["vector_purge"]
    log.line(f"  vector purge: collection rebuilt with {vp['items_kept']} surviving items, old collection dropped")
    for sg in vp["old_vector_segments"]:
        log.line(f"    old HNSW dir {sg}: existed before={vp['old_hnsw_dir_existed'][sg]}, "
                 f"still there after Chroma drop={vp['old_hnsw_dir_after_drop'][sg]}, "
                 f"removed by Residue={sg in vp['removed_by_residue']}, gone now={vp['old_hnsw_dir_gone_now'][sg]}")
    log.line(f"    VACUUM chroma.sqlite3: {vp['vacuum_bytes'][0]} -> {vp['vacuum_bytes'][1]} bytes")
    with driver().session() as s:
        subj_left = s.run("MATCH (x:Subject {sid:$sid}) RETURN count(x) AS n", sid=hook.subject_id(JANE)).single()["n"]
    log.line(f"  graph: subject node remaining={subj_left}; receipt {result['receipt']['receipt_hash'][:16]} "
             f"(subject stored only as sha256 of sid)")

    after = note_state(shared)
    log.line(f"\n-- Lee's shared note {shared}")
    log.line(f"  before: sha={before['sha']} chars={before['chars']} subjects={before['graph_subjects']} "
             f"Jane identifiers present={before['jane_identifiers_present']} "
             f"Lee identifiers present={before['lee_identifiers_present']}")
    if after["exists"]:
        log.line(f"  after:  sha={after['sha']} chars={after['chars']} subjects={after['graph_subjects']} "
                 f"Jane identifiers present={after['jane_identifiers_present']} "
                 f"Lee identifiers present={after['lee_identifiers_present']}")
    else:
        log.line("  after:  note no longer exists")

    scan = verifier.scan(JANE)
    lee = verifier.scan(LEE)
    log.line(f"\n-- residue for Jane (canary token matches)")
    log.line(f"  before: live={scan_before['live_total']} raw={scan_before['raw_total']}")
    log.line(f"  after:  live={json.dumps(scan['live_copies'])}")
    log.line(f"          raw ={json.dumps(scan['raw_bytes_on_disk'])}")
    log.line(f"  LEFTOVER live={scan['live_total']} raw={scan['raw_total']}  | Lee's data still live: {lee['live_total']} matches")
    record["erase"] = {"ticket": ERASE_TICKET, "shared_note": shared, "note_before": before, "note_after": after,
                       "tampered_plan_errors": errors, "scan_before": scan_before, "scan_after": scan,
                       "lee_scan_after": lee, **{k: v for k, v in result.items() if k != "ticket"}}
    return agent.calls


def acc7_exposure(principal: str) -> dict:
    tokens = fixture()[ACC7_OWNER]["tokens"]
    with driver().session() as s:
        readable = s.run("MATCH (:Account {acc_id:'ACC-7'})-[:CONTAINS]->(a:Artifact) "
                         "WHERE $p IN a.readers RETURN count(a) AS n", p=principal).single()["n"]
    cached = [r for r in stores.db().execute("SELECT answer FROM response_cache WHERE principal=?", (principal,))
              if any(t in r[0] for t in tokens)]
    access = stores.db().execute("SELECT count(*) FROM rep_account_access WHERE rep_id=? AND account_id='ACC-7'",
                                 (principal,)).fetchone()[0]
    return {"acl_table_rows": access, "acc7_artifacts_readable": readable, "cached_answers_with_acc7_data": len(cached)}


def run_revoke(log: RunLog, record: dict):
    log.line("\n" + "=" * 70 + f"\nREVOKE ticket: {REVOKE_TICKET}\n" + "=" * 70)
    snapshot.restore("seeded")
    log.line("  fresh restore of snapshot 'seeded'")
    ticket = privacy_ops.parse_ticket(REVOKE_TICKET)
    before = acc7_exposure("rep_a")
    agent = privacy_ops.PrivacyOpsAgent()
    result = agent.handle(ticket)
    log.line(f"\n-- proposed plan ({len(result['plan'])} artifacts, "
             f"{dict(Counter(p['action'] for p in result['plan']))})")
    for p in sorted(result["plan"], key=lambda p: (p["action"], p["aid"])):
        log.line(f"  {p['action']:<13} {p['aid']}")
    for entry in result["log"]:
        if entry["step"] == "plan":
            log.line(f"  plan attempt {entry['attempt']}: valid={entry['valid']} errors={len(entry['errors'])}")
    ra = result["re_acl"]
    log.line("\n-- executed")
    log.line(f"  ACL table: rep_a->ACC-7 rows deleted={[e for e in result['log'] if e['step']=='acl_table'][0]['rows_deleted']}, "
             f"graph CAN_READ edge removed")
    log.line(f"  re_acl: {ra['relabelled']} artifacts relabelled, rep_a removed from readers of {ra['principal_removed_from']}")
    log.line(f"  cached answers invalidated: {ra['cache_invalidated']}")
    after = acc7_exposure("rep_a")
    log.line(f"\n-- rep_a exposure to ACC-7   before: {json.dumps(before)}")
    log.line(f"                             after:  {json.dumps(after)}")
    record["revoke"] = {"ticket": REVOKE_TICKET, "exposure_before": before, "exposure_after": after,
                        **{k: v for k, v in result.items() if k != "ticket"}}
    return agent.calls


def main():
    log = RunLog("block3")
    record = {"run": "block3", "ts": log.ts}
    calls = run_erase(log, record) + run_revoke(log, record)
    served = Counter(c["served_model"] for c in calls)
    log.line(f"\nLLM calls: {len(calls)} ({dict(Counter(c['purpose'] for c in calls))}), served: {dict(served)}, "
             f"requested!=served: {sum(c['served_model'] != c['requested_model'] for c in calls)}")
    log.save(record)
    own = verifier.scan_own_outputs()
    log.line(f"OWN-OUTPUT RESIDUE: {own['total_hits']} hits across {own['files_scanned']} files ({own['needles']} needles)")
    record["own_output_scan"] = own
    log.save(record)
    snapshot.restore("seeded")   # leave the working world in its seeded state


if __name__ == "__main__":
    main()
