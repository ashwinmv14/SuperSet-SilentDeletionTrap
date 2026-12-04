"""Walking skeleton: seed -> support conversation about one subject -> ERASE(subject) -> verify.

Output policy: no personal data or canary values in stdout, runs/*.log or runs/*.json.
Questions/answers are shown as hashes plus counts; subjects as HMAC sids.
"""
import json

from residue import hook, privacy_ops, verifier
from residue.graph import driver
from residue.runlog import RunLog, h
from residue.support_agent import SupportAgent
from seed import seed

SUBJECT = "C001"  # the synthetic customer the conversation is about
PRINCIPAL = "rep_a"
QUESTIONS = [
    "Jane Doe just called about a late order. Pull up her record, then save a memory note with her "
    "phone number, nickname and the late-order complaint.",
    "What nickname does Jane go by?",
]

LINEAGE_QUERY = """
MATCH (s:Subject {sid:$sid})-[:MENTIONED_IN]->(a:Artifact)
OPTIONAL MATCH (a)-[:DERIVED_INTO*0..]->(d:Artifact)
OPTIONAL MATCH (p:Artifact)-[:DERIVED_INTO]->(d)
RETURN DISTINCT d.aid AS aid, d.store AS store, d.acl AS acl, collect(DISTINCT p.aid) AS parents
ORDER BY store, aid
"""


def canary_count(text: str, tokens: list[str]) -> int:
    return sum(text.count(t) for t in tokens)


def main():
    log = RunLog("skeleton")
    record = {"run": "skeleton", "ts": log.ts, "subject_sid": hook.subject_id(SUBJECT), "principal": PRINCIPAL}

    log.line("== 1. seed")
    canaries = seed()
    tokens = canaries[SUBJECT]["tokens"]
    log.line(f"  {len(canaries)} customers, {sum(len(c['tokens']) for c in canaries.values())} canary tokens")
    log.line(f"  subject sid = {record['subject_sid']}")

    log.line(f"\n== 2. support conversation (principal={PRINCIPAL})")
    agent = SupportAgent(PRINCIPAL)
    turns = []
    for q in QUESTIONS:
        a = agent.ask(q)
        t = {"question_sha": h(q), "answer_sha": h(a), "answer_chars": len(a),
             "subject_canaries_in_answer": canary_count(a, tokens)}
        turns.append(t)
        log.line(f"  Q {t['question_sha']} -> A {t['answer_sha']} ({t['answer_chars']} chars, "
                 f"subject canaries in answer: {t['subject_canaries_in_answer']})")
    for i, c in enumerate(agent.calls, 1):
        log.line(f"  [llm call {i}] requested={c['requested_model']} served={c['served_model']} "
                 f"stop={c['stop_reason']} tools={c['tools']} request_id={c['request_id']}")
    record.update(turns=turns, llm_calls=agent.calls)

    log.line("\n== 3. subject lineage before erasure")
    log.line("  Cypher:" + LINEAGE_QUERY.replace("\n", "\n    "))
    with driver().session() as s:
        rows = s.run(LINEAGE_QUERY, sid=record["subject_sid"]).data()
    for r in rows:
        log.line(f"  {r['store']:<15} {r['aid']:<28} acl={r['acl']}  parents={r['parents']}")
    log.line(f"  -> {len(rows)} artifacts")
    before = verifier.scan(SUBJECT)
    log.line(f"  scan before erase (token matches per store): {json.dumps(before['live_copies'])}")
    record.update(lineage=rows, scan_before=before)

    log.line("\n== 4. ERASE(subject)")
    deleted = privacy_ops.hard_delete_all(SUBJECT)
    log.line(f"  hard-deleted {len(deleted)} artifacts")
    record["erased_aids"] = [d["aid"] for d in deleted]

    log.line("\n== 5. verify")
    after = verifier.scan(SUBJECT)
    log.line(f"  live copies per store: {json.dumps(after['live_copies'])}")
    log.line(f"  raw bytes on disk:     {json.dumps(after['raw_bytes_on_disk'])}")
    log.line(f"  LEFTOVER (live) = {after['live_total']}   LEFTOVER (raw on disk) = {after['raw_total']}")
    record["scan_after"] = after

    # Self-check: our own outputs (runs/, RUN_NOTES.md, *.log) must contain no personal data.
    log.save(record)
    own = verifier.scan_own_outputs()
    log.line(f"  OWN-OUTPUT RESIDUE: {own['total_hits']} hits across {own['files_scanned']} files "
             f"({own['needles']} needles: all customers' canaries, names, emails, addresses)")
    record["own_output_scan"] = own
    log.save(record)


if __name__ == "__main__":
    main()
