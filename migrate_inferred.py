"""Migration for inferred-reference detection, applied to snapshot 'seeded' (backup kept as 'seeded_pre_inferred').

1. Adds the `orders` store (synthetic, Faker-seeded): 2 order events per customer (order ID, city, date, event),
   written through the Write Hook (explicit attribution, so they are 'identifier' edges and ERASE removes them).
   C001 gets one fixed event (delivery_failed, 2026-12-03, in the home city) so the planted references have a target.
2. Backfills every existing MENTIONED_IN edge with method + confidence 1.0:
   'identifier' if the subject is attributed explicitly (customer row, order event, trace field encrypted under the
   subject's key) or detected in the artifact's own content by the Write Hook; otherwise 'lineage' (inherited).
Prints counts only.
"""
import json
import random
import sys
from datetime import date, timedelta

from faker import Faker

from residue import config, hook, snapshot, stores
from residue.graph import driver
from residue.inferred import city_of

SNAP = sys.argv[1] if len(sys.argv) > 1 else "seeded"
EVENTS = ["ordered", "delivered", "delivery_failed", "return_requested", "refund_issued"]


def add_orders():
    fake, rng = Faker(), random.Random(7)
    Faker.seed(7)
    used = set()
    rows = list(stores.db().execute("SELECT customer_id, address FROM customers ORDER BY customer_id"))
    for r in rows:
        for k in range(2):
            oid = str(rng.randint(100000, 999999))
            while oid in used:
                oid = str(rng.randint(100000, 999999))
            used.add(oid)
            city = city_of(r["address"]) or fake.city()
            if r["customer_id"] == "C001" and k == 0:
                ev, when = "delivery_failed", date(2026, 12, 3)
            else:
                ev, when = rng.choice(EVENTS), date(2026, 11, 20) + timedelta(days=rng.randint(0, 14))
                if rng.random() < 0.3:
                    city = fake.city()    # some events happen away from home (gift deliveries etc.)
            hook.write("orders", "order_event", text=f"order {oid} {ev} {city} {when.isoformat()}",
                       customer_ids=[r["customer_id"]],
                       payload={"order_id": oid, "customer_id": r["customer_id"], "city": city,
                                "event_date": when.isoformat(), "event": ev})
    return len(rows) * 2


def _content(aid: str, store: str) -> str | None:
    d = stores.db()
    if store in ("chat_log", "memory"):
        r = d.execute(f"SELECT content FROM {store} WHERE aid=?", (aid,)).fetchone()
    elif store == "response_cache":
        r = d.execute("SELECT answer FROM response_cache WHERE aid=?", (aid,)).fetchone()   # what the hook saw
    elif store == "vector":
        got = stores.vectors().get(ids=[aid], include=["documents"])
        return got["documents"][0] if got["documents"] else None
    else:
        return None
    return r[0] if r else None


def backfill_edges() -> dict:
    sid2cid = {hook.subject_id(r[0]): r[0] for r in stores.db().execute("SELECT customer_id FROM customers")}
    trace_sids = {}
    if config.TRACES_PATH.exists():
        for line in config.TRACES_PATH.read_text().splitlines():
            span = json.loads(line)
            trace_sids[span["aid"]] = {s for f in span["fields"].values() for s in f.get("enc_sids", [])}
    with driver().session() as s:
        edges = s.run("MATCH (x:Subject)-[r:MENTIONED_IN]->(a:Artifact) WHERE r.method IS NULL "
                      "RETURN x.sid AS sid, a.aid AS aid, a.store AS store").data()
    detected = {}
    counts = {"identifier": 0, "lineage": 0}
    updates = []
    for e in edges:
        if e["store"] in ("customer_db", "orders"):
            m = "identifier"
        elif e["store"] == "traces":
            m = "identifier" if e["sid"] in trace_sids.get(e["aid"], set()) else "lineage"
        else:
            if e["aid"] not in detected:
                t = _content(e["aid"], e["store"])
                detected[e["aid"]] = hook.detect_customers(t) if t else set()
            m = "identifier" if sid2cid.get(e["sid"]) in detected[e["aid"]] else "lineage"
        counts[m] += 1
        updates.append({"sid": e["sid"], "aid": e["aid"], "m": m})
    with driver().session() as s:
        s.run("UNWIND $u AS u MATCH (:Subject {sid:u.sid})-[r:MENTIONED_IN]->(:Artifact {aid:u.aid}) "
              "SET r.method = u.m, r.confidence = 1.0", u=updates)
    return counts


def main():
    snapshot.restore(SNAP)
    if not (config.SNAPSHOT_DIR / f"{SNAP}_pre_inferred").exists():
        snapshot.save(f"{SNAP}_pre_inferred")
        snapshot.restore(SNAP)
    stores.db()   # creates orders + review_queue tables (IF NOT EXISTS)
    if stores.db().execute("SELECT count(*) FROM orders").fetchone()[0] == 0:
        print(f"order events added: {add_orders()}")
    print(f"edges backfilled: {backfill_edges()}")
    with driver().session() as s:
        print("MENTIONED_IN by method:", {r["m"]: r["n"] for r in s.run(
            "MATCH ()-[r:MENTIONED_IN]->() RETURN coalesce(r.method,'NONE') AS m, count(*) AS n")})
    snapshot.save(SNAP)
    d1 = snapshot.world_digest()
    snapshot.restore(SNAP)
    print(f"snapshot '{SNAP}' saved; restore digest matches: {d1 == snapshot.world_digest()}")


if __name__ == "__main__":
    main()
