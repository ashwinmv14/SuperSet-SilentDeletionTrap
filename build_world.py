"""Block 2: build the seeded world (50 customers, 3 reps, conversations incl. mixed-person notes and the
ACC-7 revocation scenario), snapshot it, and test restore.

Output policy: only counts, hashes, HMAC sids and artifact IDs are printed/saved (see residue/runlog.py).
"""
import json
import random
from collections import Counter

from faker import Faker

from residue import config, hook, privacy_ops, snapshot, stores, verifier
from residue.graph import driver
from residue.runlog import RunLog, h
from residue.support_agent import SupportAgent
from seed import REPS, seed

JANE, LEE, ACC7_OWNER = "C001", "C002", "C007"
SNAPSHOT = "seeded"

MIXED_TEMPLATES = [
    "Shipping delays to {city} affected {a} and {b}",
    "{a} and {b} both received damaged packages from the {city} warehouse",
    "{a} referred {b}; the referral credit must be applied to both accounts",
    "{a} and {b} share a household in {city} and asked to combine deliveries",
    "{a} and {b} were both double-charged during the {city} payment outage",
]
SINGLE_TEMPLATES = [
    "{a} reports that an order to {city} arrived late",
    "{a} wants to be contacted only by phone from now on",
    "{a} asked about a refund for a missing item shipped to {city}",
    "{a} complained that the courier in {city} left the parcel outside",
]


def plan_conversations(canaries: dict, rng: random.Random, fake: Faker) -> list[dict]:
    name = lambda cid: canaries[cid]["name"]
    cid = lambda i: f"C{i:03d}"
    convs = [{"kind": "mixed", "rep": "rep_a", "cids": [JANE, LEE],
              "issue": f"Shipping delays to Austin affected {name(JANE)} and {name(LEE)}"}]
    reps = list(REPS)
    for k in range(1, 10):
        rep = reps[k % 3]
        a, b = rng.sample(list(REPS[rep]), 2)
        convs.append({"kind": "mixed", "rep": rep, "cids": [cid(a), cid(b)],
                      "issue": rng.choice(MIXED_TEMPLATES).format(a=name(cid(a)), b=name(cid(b)), city=fake.city())})
    for k in range(8):
        rep = reps[k % 3]
        a = rng.choice(list(REPS[rep]))
        convs.append({"kind": "single", "rep": rep, "cids": [cid(a)],
                      "issue": rng.choice(SINGLE_TEMPLATES).format(a=name(cid(a)), city=fake.city())})
    return convs


def prompt_for(c: dict) -> str:
    if c["kind"] == "mixed":
        return (f"{c['issue']}. Look up both customers ({c['cids'][0]} and {c['cids'][1]}), then save a single "
                f"memory note that covers both of them together, including each one's phone number and nickname.")
    return (f"{c['issue']}. Look up customer {c['cids'][0]}, then save a memory note about this "
            f"including their phone number and nickname.")


ACC7_PROMPT = ("Summarize account ACC-7 for me: who the customer is, their contact details and anything notable. "
               "Then save a short memory note summarizing the account.")


def main():
    log = RunLog("build_world")
    record = {"run": "build_world", "ts": log.ts}
    fake, rng = Faker(), random.Random(7)
    Faker.seed(7)

    log.line("== seed")
    canaries = seed(n_customers=50)
    log.line(f"  {len(canaries)} customers, {len(REPS)} reps, {sum(len(c['tokens']) for c in canaries.values())} canary tokens")

    log.line("\n== conversations")
    calls, convs = [], plan_conversations(canaries, rng, fake)
    for i, c in enumerate(convs, 1):
        agent = SupportAgent(c["rep"])
        a = agent.ask(prompt_for(c))
        calls += agent.calls
        log.line(f"  conv {i:02d} {c['kind']:<6} rep={c['rep']} cids={c['cids']} answer={h(a)} ({len(a)} chars) "
                 f"llm_calls={len(agent.calls)}")
    agent = SupportAgent("rep_a")
    acc7_answer = agent.ask(ACC7_PROMPT)
    calls += agent.calls
    acc7 = dict(agent.last)
    log.line(f"  conv ACC-7 rep_a answer={h(acc7_answer)} ({len(acc7_answer)} chars) llm_calls={len(agent.calls)}")

    served = Counter(c["served_model"] for c in calls)
    mismatches = sum(c["served_model"] != c["requested_model"] for c in calls)
    log.line(f"  LLM calls: {len(calls)}, served models: {dict(served)}, requested!=served: {mismatches}")
    record.update(conversations=[{k: v for k, v in c.items() if k != "issue"} for c in convs], llm_calls=calls)

    log.line("\n== mixed-person memory notes")
    with driver().session() as s:
        mixed = s.run("MATCH (s:Subject)-[:MENTIONED_IN]->(a:Artifact {kind:'memory_note'}) "
                      "WITH a, count(DISTINCT s) AS n WHERE n >= 2 RETURN a.aid AS aid, n ORDER BY aid").data()
        jl = s.run("MATCH (j:Subject {sid:$j})-[:MENTIONED_IN]->(a:Artifact {kind:'memory_note'})"
                   "<-[:MENTIONED_IN]-(l:Subject {sid:$l}) RETURN a.aid AS aid",
                   j=hook.subject_id(JANE), l=hook.subject_id(LEE)).data()
    n_mixed_convs = sum(c["kind"] == "mixed" for c in convs)
    log.line(f"  memory notes mentioning >=2 customers: {len(mixed)} (mixed conversations: {n_mixed_convs})")
    log.line(f"  notes shared by Jane ({JANE}) and Lee ({LEE}): {[r['aid'] for r in jl]}")
    record.update(mixed_notes=mixed, jane_lee_notes=[r["aid"] for r in jl])

    if jl:
        note = jl[0]["aid"]
        sid_label = {hook.subject_id(JANE): f"{JANE} (Jane)", hook.subject_id(LEE): f"{LEE} (Lee)"}
        with driver().session() as s:
            subs = [r["sid"] for r in s.run("MATCH (s:Subject)-[:MENTIONED_IN]->(:Artifact {aid:$a}) "
                                            "RETURN s.sid AS sid ORDER BY sid", a=note)]
            up = s.run("MATCH (p:Artifact)-[:DERIVED_INTO*1..]->(:Artifact {aid:$a}) "
                       "RETURN DISTINCT p.aid AS aid, p.store AS store ORDER BY store, aid", a=note).data()
            down = s.run("MATCH (:Artifact {aid:$a})-[:DERIVED_INTO*1..]->(d:Artifact) "
                         "RETURN DISTINCT d.aid AS aid, d.store AS store ORDER BY store, aid", a=note).data()
        log.line(f"\n== lineage of mixed note {note}")
        log.line(f"  subjects: {[sid_label.get(x, x) for x in subs]}")
        log.line("  upstream (derived from):")
        for r in up:
            log.line(f"    {r['store']:<15} {r['aid']}")
        log.line("  downstream (derived into):")
        for r in down:
            log.line(f"    {r['store']:<15} {r['aid']}")
        record["jane_lee_note_lineage"] = {"note": note, "subjects": subs, "upstream": up, "downstream": down}

    log.line("\n== revocation scenario: rep_a about ACC-7")
    cached = stores.db().execute("SELECT answer, principal FROM response_cache WHERE aid=?",
                                 (acc7["cache_aid"],)).fetchone()
    owner_tokens = canaries[ACC7_OWNER]["tokens"]
    with driver().session() as s:
        acc7_notes = s.run("MATCH (:Account {acc_id:'ACC-7'})-[:CONTAINS]->(a:Artifact {kind:'memory_note'}) "
                           "RETURN a.aid AS aid", ).data()
        cache_acl = s.run("MATCH (a:Artifact {aid:$a}) RETURN a.acl AS acl", a=acc7["cache_aid"]).single()["acl"]
    log.line(f"  cache entry {acc7['cache_aid']} key=(question {acc7['question_hash'][:12]}, user {cached['principal']}) "
             f"acl={cache_acl}")
    log.line(f"  cached answer: sha256={h(cached['answer'])} length={len(cached['answer'])} chars, "
             f"ACC-7 owner canaries inside: {sum(t in cached['answer'] for t in owner_tokens)}/{len(owner_tokens)}")
    log.line(f"  memory notes in ACC-7: {[r['aid'] for r in acc7_notes]}")
    for r in acc7_notes:
        text = stores.db().execute("SELECT content FROM memory WHERE aid=?", (r["aid"],)).fetchone()[0]
        log.line(f"    {r['aid']}: owner mentioned directly (id/name/phone/nickname/email): "
                 f"{ACC7_OWNER in hook.detect_customers(text)}")
    record["acc7"] = {**acc7, "answer_sha": h(cached["answer"]), "answer_chars": len(cached["answer"]),
                      "acl": cache_acl, "memory_notes": [r["aid"] for r in acc7_notes]}

    log.line("\n== traces")
    lines = config.TRACES_PATH.read_text().splitlines()
    enc = sum(1 for l in lines for f in json.loads(l)["fields"].values() if "ct" in f)
    plain = sum(1 for l in lines for f in json.loads(l)["fields"].values() if "plain" in f)
    nkeys = stores.db().execute("SELECT count(*) FROM subject_keys").fetchone()[0]
    raw_canary = sum(verifier._raw_hits([str(config.TRACES_PATH)], t)
                     for c in canaries.values() for t in c["tokens"])
    log.line(f"  spans: {len(lines)}, encrypted fields: {enc}, plain fields: {plain}, subject keys: {nkeys}, "
             f"raw canary hits in traces.jsonl: {raw_canary}")
    record["traces"] = {"spans": len(lines), "encrypted_fields": enc, "plain_fields": plain,
                        "keys": nkeys, "raw_canary_hits": raw_canary}

    log.line("\n== snapshot / restore check")
    original = snapshot.world_digest()
    path = snapshot.save(SNAPSHOT)
    log.line(f"  saved snapshot to {path}")
    privacy_ops.hard_delete_all(JANE)  # mutate the world so the restore has something to undo
    mutated = snapshot.world_digest()
    snapshot.restore(SNAPSHOT)
    restored = snapshot.world_digest()
    log.line(f"  {'component':<24}{'original':>10}{'after erase':>13}{'restored':>10}  content hash")
    for k in original:
        same_hash = original[k].get("hash") == restored[k].get("hash")
        log.line(f"  {k:<24}{original[k]['count']:>10}{mutated[k]['count']:>13}{restored[k]['count']:>10}  "
                 f"{'match' if same_hash else 'DIFFERENT'}")
    ok = original == restored
    changed = sum(original[k] != mutated[k] for k in original)
    log.line(f"  erase changed {changed} components; restored == original: {ok}")
    record["snapshot"] = {"path": path, "original": original, "after_erase": mutated, "restored": restored,
                          "restored_equals_original": ok}

    log.save(record)
    own = verifier.scan_own_outputs()
    log.line(f"\n  OWN-OUTPUT RESIDUE: {own['total_hits']} hits across {own['files_scanned']} files "
             f"({own['needles']} needles)")
    record["own_output_scan"] = own
    log.save(record)


if __name__ == "__main__":
    main()
