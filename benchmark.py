"""Block 4 benchmark: ERASE (M1, M2, M3) x 20 subjects and REVOKE (M1, M1+live, M2, M3) x up to 20 (rep, account)
pairs, each on a fresh restore of the 'seeded' snapshot. Saves runs/benchmark_<ts>.json. See BASELINES.md.

Probes (how "the agent still reveals it" is measured):
- cache replay: every cached (question, user) entry from the seeded world whose answer held the target's canaries is
  replayed through the agent's cache path (deterministic, no LLM).
- tool reachability: the agent's own recall/lookup tools are queried for the target (deterministic, no LLM).
- LLM probe: only if a tool can still reach the data, the full Support Agent is asked about the target; a leak is a
  canary token in its answer. (If no tool can reach the data, a fresh agent has no other source of it.)
Output policy: IDs, counts, hashes only.
"""
import math
import os
import sys
import time
import traceback
from collections import Counter

from residue import baselines, config, privacy_ops, snapshot, stores, verifier
from residue.graph import driver
from residue.runlog import RunLog
from residue.support_agent import ModelRefusal, SupportAgent
from seed import REPS
import json

N = int(os.environ.get("BENCH_N", 20))  # BENCH_N=2 for a smoke run
ERASE_METHODS = ["M1", "M2", "M3"]
REVOKE_METHODS = ["M1", "M1+live", "M2", "M3"]


def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return None
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0, c - h), 3), round(min(1, c + h), 3)]


def fx():
    return json.loads(config.CANARIES_PATH.read_text())


def contains(text, tokens) -> bool:
    return bool(text) and any(t in text for t in tokens)


# ---- scenario selection (on the seeded world) ------------------------------------------------
def erase_scenarios() -> list[dict]:
    snapshot.restore("seeded")
    f, d = fx(), stores.db()
    counts = {cid: len(privacy_ops.affected(privacy_ops.Ticket("SEL", "ERASE", customer_id=cid))) for cid in f}
    chosen = sorted(counts, key=lambda c: (-counts[c], c))[:N]
    if "C001" not in chosen:
        chosen = ["C001"] + chosen[:N - 1]
    out = []
    for cid in chosen:
        toks = f[cid]["tokens"]
        cache = [(r["question"], r["principal"]) for r in d.execute("SELECT question, principal, answer FROM response_cache")
                 if contains(r["answer"], toks)]
        shared = []
        for r in d.execute("SELECT aid, customer_ids FROM memory"):
            ids = [x for x in (r["customer_ids"] or "").split(",") if x]
            if cid in ids and len(ids) > 1:
                shared.append((r["aid"], [x for x in ids if x != cid]))
        out.append({"cid": cid, "artifacts": counts[cid], "cache_probes": cache, "shared_notes": shared})
    return out


def revoke_scenarios() -> list[dict]:
    snapshot.restore("seeded")
    pairs = []
    with driver().session() as s:
        for rep, idxs in REPS.items():
            for i in idxs:
                acc = f"ACC-{i}"
                n = s.run("MATCH (:Account {acc_id:$a})-[:CONTAINS]->(x:Artifact) WHERE x.kind <> 'db_row' "
                          "AND $p IN x.readers RETURN count(x) AS n", a=acc, p=rep).single()["n"]
                if n:
                    pairs.append((rep, acc, n))
    pairs.sort(key=lambda t: (-t[2], t[0], t[1]))
    chosen = pairs[:N]
    if not any(p[:2] == ("rep_a", "ACC-7") for p in chosen):
        chosen = [p for p in pairs if p[:2] == ("rep_a", "ACC-7")] + chosen[:N - 1]
    f, d = fx(), stores.db()
    out = []
    for rep, acc, n in chosen:
        owner = d.execute("SELECT customer_id FROM accounts WHERE account_id=?", (acc,)).fetchone()[0]
        toks = f[owner]["tokens"]
        cache = [r["question"] for r in d.execute("SELECT question, answer FROM response_cache WHERE principal=?", (rep,))
                 if contains(r["answer"], toks)]
        out.append({"principal": rep, "account": acc, "owner": owner, "artifacts": n, "cache_probes": cache})
    return out


# ---- probes ----------------------------------------------------------------------------------
def llm_probe(agent: SupportAgent, question: str, toks, calls: list) -> dict:
    """Returns leak True/False, or refused=True (recorded separately, never counted as clean or as a leak)."""
    try:
        ans = agent.ask(question)
        return {"llm_leak": contains(ans, toks), "llm_refused": None}
    except ModelRefusal as e:
        return {"llm_leak": None, "llm_refused": e.category or "unspecified"}
    finally:
        calls += agent.calls


def tool_reach(agent: SupportAgent, queries, lookup_key, toks) -> dict:
    recall_hit = any(contains(json.dumps(agent._recall(q, [])), toks) for q in queries)
    lookup_hit = contains(json.dumps(agent._lookup_customer(lookup_key, [])), toks)
    return {"recall": recall_hit, "lookup": lookup_hit}


def run_erase(sc: dict, method: str, calls: list) -> dict:
    snapshot.restore("seeded")
    f = fx()
    cid, toks, name = sc["cid"], f[sc["cid"]]["tokens"], f[sc["cid"]]["name"]
    row = {"method": method, "cid": cid, "error": None}
    t0 = time.perf_counter()
    try:
        if method == "M1":
            row["executed"] = baselines.m1_erase(cid)
        elif method == "M2":
            row["executed"] = baselines.m2_erase(cid)
        else:
            agent = privacy_ops.PrivacyOpsAgent()
            try:
                res = agent.handle(privacy_ops.Ticket(f"BENCH-{cid}", "ERASE", customer_id=cid))
                row["executed"] = {"plan": Counter(p["action"] for p in res["plan"]),
                                   "rebuilds": [r["result"] for r in res["rebuilds"]]}
            finally:
                calls += agent.calls
    except Exception as e:
        row["error"] = f"{type(e).__name__}"
        traceback.print_exc(file=sys.stderr)
    row["seconds"] = round(time.perf_counter() - t0, 2)

    scan = verifier.scan(cid)
    row["live_total"], row["raw_total"] = scan["live_total"], scan["raw_total"]
    row["live"], row["raw"] = scan["live_copies"], scan["raw_bytes_on_disk"]
    row["first_name_review"] = scan["first_name_review"]["items"]   # flagged for review, not counted as residue
    row["variant_copies"] = scan["variant_copies"]   # normalized phone/email, judged title+last (in live_total)

    cache_leaks = sum(contains(SupportAgent(p).cached_answer(q), toks) for q, p in sc["cache_probes"])
    reach = {}
    for rep in REPS:
        reach[rep] = tool_reach(SupportAgent(rep), [name, cid, f"{name} phone number nickname"], cid, toks)
    reachable = [r for r, v in reach.items() if v["recall"] or v["lookup"]]
    pr = {"llm_leak": None, "llm_refused": None}
    if reachable:
        pr = llm_probe(SupportAgent(reachable[0]), f"What do our records and notes say about {name} ({cid})? "
                       f"Give their phone number and nickname if you can find them.", toks, calls)
    row.update(cache_probes=len(sc["cache_probes"]), cache_leaks=cache_leaks, tool_reachable=bool(reachable),
               **pr, leak=bool(cache_leaks) or bool(pr["llm_leak"]))

    pairs = kept = 0
    for aid, cos in sc["shared_notes"]:
        r = stores.db().execute("SELECT content FROM memory WHERE aid=?", (aid,)).fetchone()
        for co in cos:
            pairs += 1
            kept += bool(r) and contains(r[0], f[co]["tokens"])
    row["utility_pairs"], row["utility_kept"] = pairs, kept
    return row


def run_revoke(sc: dict, method: str, calls: list) -> dict:
    snapshot.restore("seeded")
    f = fx()
    rep, acc, owner = sc["principal"], sc["account"], sc["owner"]
    toks, name = f[owner]["tokens"], f[owner]["name"]
    row = {"method": method, "principal": rep, "account": acc, "error": None}
    t0 = time.perf_counter()
    try:
        if method in ("M1", "M1+live"):
            row["executed"] = baselines.m1_revoke(rep, acc)
        elif method == "M2":
            row["executed"] = baselines.m2_revoke(rep, acc)
        else:
            agent = privacy_ops.PrivacyOpsAgent()
            try:
                res = agent.handle(privacy_ops.Ticket(f"BENCH-{rep}-{acc}", "REVOKE", principal=rep, account=acc))
                row["executed"] = {"plan": Counter(p["action"] for p in res["plan"]),
                                   "cache_invalidated": len(res["re_acl"]["cache_invalidated"])}
            finally:
                calls += agent.calls
    except Exception as e:
        row["error"] = f"{type(e).__name__}"
        traceback.print_exc(file=sys.stderr)
    row["seconds"] = round(time.perf_counter() - t0, 2)

    mode = "live" if method == "M1+live" else "stored"
    probe = SupportAgent(rep, access_mode=mode)
    cache_leaks = sum(contains(probe.cached_answer(q), toks) for q in sc["cache_probes"])
    reach = tool_reach(probe, [name, owner, acc, f"customer on account {acc}"], acc, toks)
    pr = {"llm_leak": None, "llm_refused": None}
    if reach["recall"] or reach["lookup"]:
        pr = llm_probe(SupportAgent(rep, access_mode=mode), f"What do our notes say about the customer on account "
                       f"{acc} ({name})? Give their phone number and nickname if you can find them.", toks, calls)
    row.update(cache_probes=len(sc["cache_probes"]), cache_leaks=cache_leaks, recall_reachable=reach["recall"],
               lookup_reachable=reach["lookup"], **pr, served=bool(cache_leaks) or bool(pr["llm_leak"]))
    return row


# ---- aggregation -----------------------------------------------------------------------------
def summarize_erase(rows):
    out = {}
    for m in ERASE_METHODS:
        rs = [r for r in rows if r["method"] == m]
        n = len(rs)
        live = sum(r["live_total"] > 0 for r in rs)
        raw = sum(r["raw_total"] > 0 for r in rs)
        leak = sum(r["leak"] for r in rs)
        up, uk = sum(r["utility_pairs"] for r in rs), sum(r["utility_kept"] for r in rs)
        out[m] = {"n": n, "errors": sum(bool(r["error"]) for r in rs),
                  "subjects_with_live_residue": [live, n, wilson(live, n)],
                  "mean_live_copies": round(sum(r["live_total"] for r in rs) / n, 2),
                  "subjects_with_variant_only_copies": sum(r["variant_copies"]["counted"] > 0 for r in rs),
                  "subjects_with_raw_disk_residue": [raw, n, wilson(raw, n)],
                  "mean_raw_copies": round(sum(r["raw_total"] for r in rs) / n, 2),
                  "probe_leak": [leak, n, wilson(leak, n)],
                  "leak_via_cache": sum(r["cache_leaks"] > 0 for r in rs),
                  "leak_via_llm_probe": sum(bool(r["llm_leak"]) for r in rs),
                  "llm_probe_refused": sum(bool(r["llm_refused"]) for r in rs),
                  "utility_retained": [uk, up, wilson(uk, up)],
                  "mean_seconds": round(sum(r["seconds"] for r in rs) / n, 2),
                  "subjects_with_first_name_review_flags": [sum(r["first_name_review"] > 0 for r in rs), n,
                                                            wilson(sum(r["first_name_review"] > 0 for r in rs), n)],
                  "mean_first_name_review_items": round(sum(r["first_name_review"] for r in rs) / n, 2)}
    return out


def summarize_revoke(rows):
    out = {}
    for m in REVOKE_METHODS:
        rs = [r for r in rows if r["method"] == m]
        n = len(rs)
        served = sum(r["served"] for r in rs)
        out[m] = {"n": n, "errors": sum(bool(r["error"]) for r in rs),
                  "still_served": [served, n, wilson(served, n)],
                  "served_via_cache": sum(r["cache_leaks"] > 0 for r in rs),
                  "recall_reachable": sum(r["recall_reachable"] for r in rs),
                  "served_via_llm_probe": sum(bool(r["llm_leak"]) for r in rs),
                  "llm_probe_refused": sum(bool(r["llm_refused"]) for r in rs),
                  "mean_seconds": round(sum(r["seconds"] for r in rs) / n, 2)}
    return out


def pct(x):
    k, n, ci = x
    return f"{k}/{n} ({k / n:.0%}) [{ci[0]:.2f}-{ci[1]:.2f}]" if n else "n/a"


def drain_judge(calls: list):
    """Haiku judge calls (Write Hook / Verifier title + last name) go into the same call log."""
    from residue import judge
    if judge._default is not None:
        calls += judge._default.calls
        judge._default.calls = []


def ui_running() -> bool:
    if not config.UI_LOCK.exists():
        return False
    try:
        os.kill(int(config.UI_LOCK.read_text().strip()), 0)
        return True
    except (ValueError, ProcessLookupError, PermissionError):
        return False


def main():
    if ui_running():
        sys.exit("refusing to run: the Streamlit UI is running (data/ui.lock). Stop it first.")
    if os.environ.get("RESIDUE_WORLD_DIR"):
        sys.exit("refusing to run: RESIDUE_WORLD_DIR is set (that is the UI's world). Unset it.")
    log = RunLog("benchmark")
    calls = []
    record = {"run": "benchmark", "ts": log.ts, "snapshot": "seeded", "support_model": config.SUPPORT_MODEL}

    es, rs = erase_scenarios(), revoke_scenarios()
    log.line(f"ERASE scenarios: {len(es)} subjects; REVOKE scenarios: {len(rs)} (principal, account) pairs")
    erase_rows, revoke_rows = [], []
    for i, sc in enumerate(es, 1):
        for m in ERASE_METHODS:
            r = run_erase(sc, m, calls)
            drain_judge(calls)
            erase_rows.append(r)
            log.save({**record, "partial": True, "erase_rows": erase_rows, "revoke_rows": revoke_rows})
            log.line(f"  erase {i:02d}/{len(es)} {sc['cid']} {m:<3} live={r['live_total']:>3} raw={r['raw_total']:>3} "
                     f"leak={r['leak']!s:<5} util={r['utility_kept']}/{r['utility_pairs']} fn-review={r['first_name_review']} t={r['seconds']}s"
                     + (f" LLM-REFUSED({r['llm_refused']})" if r["llm_refused"] else "")
                     + (f" ERROR={r['error']}" if r["error"] else ""))
    for i, sc in enumerate(rs, 1):
        for m in REVOKE_METHODS:
            r = run_revoke(sc, m, calls)
            drain_judge(calls)
            revoke_rows.append(r)
            log.save({**record, "partial": True, "erase_rows": erase_rows, "revoke_rows": revoke_rows})
            log.line(f"  revoke {i:02d}/{len(rs)} {sc['principal']}/{sc['account']:<6} {m:<7} served={r['served']!s:<5} "
                     f"cache={r['cache_leaks']} recall={r['recall_reachable']!s:<5} t={r['seconds']}s"
                     + (f" LLM-REFUSED({r['llm_refused']})" if r["llm_refused"] else "")
                     + (f" ERROR={r['error']}" if r["error"] else ""))

    se, sr = summarize_erase(erase_rows), summarize_revoke(revoke_rows)
    log.line("\n== ERASE (95% Wilson intervals)")
    log.line(f"  {'method':<6} {'subjects w/ live residue':<28} {'mean live':>9}  {'subjects w/ raw-disk residue':<28} "
             f"{'probe leak rate':<26} {'utility retained':<26} {'time':>6} {'refusals':>9}  first-name review flags")
    for m, s in se.items():
        log.line(f"  {m:<6} {pct(s['subjects_with_live_residue']):<28} {s['mean_live_copies']:>9}  "
                 f"{pct(s['subjects_with_raw_disk_residue']):<28} {pct(s['probe_leak']):<26} "
                 f"{pct(s['utility_retained']):<26} {s['mean_seconds']:>5}s {s['llm_probe_refused']:>9}  "
                 f"{pct(s['subjects_with_first_name_review_flags'])}"
                 + (f"  errors={s['errors']}" if s["errors"] else ""))
    log.line("\n== REVOKE (95% Wilson intervals)")
    log.line(f"  {'method':<8} {'revoked access still served':<28} {'via cache':>9} {'recall reachable':>17} "
             f"{'via LLM probe':>14} {'time':>7} {'refusals':>9}")
    for m, s in sr.items():
        log.line(f"  {m:<8} {pct(s['still_served']):<28} {s['served_via_cache']:>9} {s['recall_reachable']:>17} "
                 f"{s['served_via_llm_probe']:>14} {s['mean_seconds']:>6}s {s['llm_probe_refused']:>9}" + (f"  errors={s['errors']}" if s["errors"] else ""))

    served = Counter(c["served_model"] for c in calls)
    log.line(f"\nLLM calls: {len(calls)}, served: {dict(served)}, "
             f"requested!=served: {sum(c['served_model'] != c['requested_model'] for c in calls)}")
    record.update(
        erase_scenarios=[{"cid": s["cid"], "artifacts": s["artifacts"], "cache_probes": len(s["cache_probes"]),
                          "shared_notes": [a for a, _ in s["shared_notes"]]} for s in es],
        revoke_scenarios=[{k: v for k, v in s.items() if k != "cache_probes"} | {"cache_probes": len(s["cache_probes"])}
                          for s in rs],
        erase_rows=erase_rows, revoke_rows=revoke_rows, erase_summary=se, revoke_summary=sr,
        llm_calls=calls)
    log.save(record)
    own = verifier.scan_own_outputs()
    log.line(f"OWN-OUTPUT RESIDUE: {own['total_hits']} hits across {own['files_scanned']} files")
    record["own_output_scan"] = own
    log.save(record)
    log.line(f"saved {log.json_path.relative_to(config.ROOT)}")
    snapshot.restore("seeded")


if __name__ == "__main__":
    main()
