"""Inferred-reference evaluation for C001 on a fresh restore of 'seeded'.

Plants 3 indirect references to C001 (no name, ID, phone, email, nickname) and 2 decoys that share C001's event city
and date but are not C001, all through the Write Hook. Then runs Residue ERASE(C001), which first runs inferred-reference
detection. Reports caught (inferred edge, erased), queued (review_queue, pending human review), missed, and false
positives. Output: artifact IDs, reason codes, verdicts, confidences. Never text.
"""
import json

from residue import config, hook, inferred, privacy_ops, snapshot, stores
from residue.graph import driver
from residue.runlog import RunLog

CID = "C001"


def plant(prof: dict) -> list[dict]:
    e1 = next(e for e in prof["events"] if e["event"] == "delivery_failed")
    e2 = next(e for e in prof["events"] if e["order_id"] != e1["order_id"])
    city, d1 = e1["city"], e1["date"]
    specs = [  # (label, is_c001, store, text)
        ("R1 order ID in another customer's chat", True, "chat_log",
         f"Same thing happened to the woman who ordered #{e1['order_id']}, she got double-charged too, the rep told me."),
        ("R2 city + date in a memory note (+ embedding)", True, "memory",
         f"Follow-up needed: the {city} customer whose delivery failed on {d1} still has not been re-sent the parcel."),
        ("R3 second order ID in a rep's chat turn", True, "chat_log",
         f"Escalating order #{e2['order_id']} again: the replacement for that customer never shipped."),
        ("D1 walk-in visitor, same city + date", False, "memory",
         f"A walk-in visitor in {city} on {d1} asked whether we ship to PO boxes; they do not have an account with us."),
        ("D2 courier notice, same city + date", False, "chat_log",
         f"Courier notice: road closures in {city} on {d1} delayed deliveries in the area; no customer details given."),
    ]
    out = []
    for i, (label, truth, store, text) in enumerate(specs):
        if store == "chat_log":
            aid = hook.write("chat_log", "chat_turn", text,
                             payload={"session_id": f"plant-{i}", "principal": "rep_b", "role": "user" if i == 0 else "rep"})
        else:
            aid = hook.write("memory", "memory_note", text)
        extra = []
        if i == 1:
            extra.append(hook.write("vector", "embedding", text, parents=[aid], payload={"source": aid}))
        with driver().session() as s:
            tagged = s.run("MATCH (:Subject {sid:$sid})-[:MENTIONED_IN]->(:Artifact {aid:$aid}) RETURN count(*) AS n",
                           sid=hook.subject_id(CID), aid=aid).single()["n"] > 0
        out.append({"label": label, "is_c001": truth, "aid": aid, "children": extra, "hook_tagged_c001": tagged})
    return out


def exists(aid: str) -> bool:
    with driver().session() as s:
        return s.run("MATCH (a:Artifact {aid:$aid}) RETURN count(a) AS n", aid=aid).single()["n"] > 0


def main():
    log = RunLog("inferred")
    snapshot.restore("seeded")
    prof = inferred.profile(CID)
    planted = plant(prof)
    log.line(f"planted {len(planted)} artifacts; hook-tagged C001: {sum(p['hook_tagged_c001'] for p in planted)}")

    agent = privacy_ops.PrivacyOpsAgent()
    res = agent.handle(privacy_ops.parse_ticket(f"DSR-002: erase customer {CID}"))
    inf = res["inferred"]
    by_aid = {r["aid"]: r for r in inf["results"]}
    plan_aids = {p["aid"] for p in res["plan"]}
    pending = {p["aid"] for p in res["receipt"]["pending_human_review"]}

    rows, tally = [], {"caught": 0, "queued": 0, "missed": 0, "false_positive": 0, "decoy_queued": 0, "decoy_ignored": 0}
    for p in planted:
        r = by_aid.get(p["aid"])
        decision = r["decision"] if r else "not_a_candidate"
        if p["is_c001"]:
            outcome = {"inferred_edge": "caught", "review_queue": "queued"}.get(decision, "missed")
        else:
            outcome = {"inferred_edge": "false_positive", "review_queue": "decoy_queued"}.get(decision, "decoy_ignored")
        tally[outcome] += 1
        rows.append({**p, "candidate_reasons": r["reasons"] if r else [], "haiku_answer": r["answer"] if r else None,
                     "p_refers": r["p_refers"] if r else None, "decision": decision, "outcome": outcome,
                     "in_erase_plan": p["aid"] in plan_aids, "exists_after_erase": exists(p["aid"]),
                     "children_exist_after_erase": [exists(c) for c in p["children"]],
                     "in_receipt_pending_review": p["aid"] in pending})
    planted_ids = {p["aid"] for p in planted} | {c for p in planted for c in p["children"]}
    children = [{**r, "child_of": next(p["label"][:2] for p in planted if a in p["children"])}
                for a, r in by_aid.items() if a in planted_ids and a not in {p["aid"] for p in planted}]
    natural = [r for a, r in by_aid.items() if a not in planted_ids]
    log.line(f"candidates={inf['candidates']} (planted {len(planted) - sum(by_aid.get(p['aid']) is None for p in planted)}, "
             f"planted children {len(children)}, pre-existing {len(natural)}); edges={inf['inferred_edges']} queued={inf['queued']} ignored={inf['ignored']}")
    for r in rows:
        log.line(f"  {r['label']:<46} {r['aid']:<26} reasons={','.join(r['candidate_reasons']) or '-':<17} "
                 f"haiku={r['haiku_answer']} p={r['p_refers']} -> {r['decision']:<14} {r['outcome']:<15} "
                 f"erased={not r['exists_after_erase']} pending_in_receipt={r['in_receipt_pending_review']}")
    for r in children:
        log.line(f"  planted child of {r['child_of']}: {r['aid']:<26} reasons={','.join(r['reasons'])} p={r['p_refers']} -> {r['decision']} "
                 f"erased={not exists(r['aid'])}")
    for r in natural:
        log.line(f"  pre-existing candidate {r['aid']:<26} reasons={','.join(r['reasons'])} p={r['p_refers']} -> {r['decision']}")
    log.line(f"TALLY {json.dumps(tally)}")
    log.line(f"receipt pending_human_review: {len(res['receipt']['pending_human_review'])} item(s)")
    served = sorted({c["served_model"] for c in agent.calls})
    log.line(f"LLM calls: {len(agent.calls)} served={served} "
             f"requested!=served={sum(c['served_model'] != c['requested_model'] for c in agent.calls)} "
             f"refusals={sum(c['stop_reason'] == 'refusal' for c in agent.calls)}")
    log.save({"subject": CID, "sid": hook.subject_id(CID), "thresholds": {"edge": inferred.EDGE_MIN, "review": inferred.REVIEW_MIN},
              "planted": rows, "planted_children_candidates": children, "pre_existing_candidates": natural, "tally": tally,
              "erase": {"affected": res["affected"], "hard_deleted": res["hard_deleted"],
                        "receipt_hash": res["receipt"]["receipt_hash"],
                        "pending_human_review": res["receipt"]["pending_human_review"]},
              "llm_calls": agent.calls})
    log.line(f"saved {log.json_path.relative_to(config.ROOT)}")
    snapshot.restore("seeded")


if __name__ == "__main__":
    main()
