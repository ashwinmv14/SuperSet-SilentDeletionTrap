"""Seed a deterministic synthetic world: 5 customers with canary tokens, 2 reps, ACL table."""
import json
import random
import shutil

from faker import Faker

from residue import acl, config, hook, stores
from residue.graph import driver

FORCED_NAMES = ["Jane Doe", "Lee Park"]  # stable names for the demo; the rest come from Faker
# Overlapping rep coverage. rep_a covers ACC-1..20 (incl. ACC-7, the revocation scenario).
REPS = {"rep_a": range(1, 21), "rep_b": range(15, 36), "rep_c": range(30, 51)}


def account_id(i: int) -> str:
    return f"ACC-{i}"


def reset():
    stores.close()
    if config.DB_PATH.exists():
        config.DB_PATH.unlink()
    shutil.rmtree(config.CHROMA_DIR, ignore_errors=True)
    config.TRACES_PATH.unlink(missing_ok=True)
    with driver().session() as s:
        s.run("MATCH (n) DETACH DELETE n")
        for label, prop in [("Artifact", "aid"), ("Subject", "sid"), ("Account", "acc_id"), ("Principal", "pid")]:
            s.run(f"CREATE INDEX {label.lower()}_{prop} IF NOT EXISTS FOR (n:{label}) ON (n.{prop})")


def seed(n_customers: int = 50, seed_value: int = 42) -> dict:
    reset()
    fake = Faker()
    Faker.seed(seed_value)
    rng = random.Random(seed_value)
    d = stores.db()

    canaries = {}
    for i in range(1, n_customers + 1):
        cid, acc = f"C{i:03d}", account_id(i)
        name = FORCED_NAMES[i - 1] if i <= len(FORCED_NAMES) else fake.unique.name()
        # Canary tokens: unique strings that exist nowhere else, so scans are exact matches.
        phone = f"+1-555-{rng.randint(700, 999)}-{rng.randint(1000, 9999)}"
        nickname = f"{fake.color_name().replace(' ', '')}{fake.word().title()}{rng.randint(10, 99)}"
        email, address = fake.email(), fake.address().replace("\n", ", ")
        d.execute("INSERT INTO accounts VALUES(?,?)", (acc, cid))
        hook.write("customer_db", "db_row", text=f"{name} {phone} {nickname}", customer_ids=[cid], payload={
            "customer_id": cid, "name": name, "email": email, "phone": phone,
            "nickname": nickname, "address": address, "account_id": acc,
        })
        # tokens = canaries for exact-match scans; pii = other personal fields, used only by the output leak guard
        canaries[cid] = {"name": name, "tokens": [phone, nickname], "pii": [email, address]}

    with driver().session() as s:
        for rep, idxs in REPS.items():
            d.execute("INSERT INTO reps VALUES(?,?)", (rep, fake.name()))
            for acc in map(account_id, idxs):
                d.execute("INSERT INTO rep_account_access VALUES(?,?)", (rep, acc))
                s.run("MERGE (p:Principal {pid:$p, role:'rep'}) MERGE (a:Account {acc_id:$a}) "
                      "MERGE (p)-[:CAN_READ]->(a)", p=rep, a=acc)

    acl.refresh()  # customer rows were written before principals existed; materialize their readers labels now
    config.CANARIES_PATH.write_text(json.dumps(canaries, indent=2))
    return canaries


if __name__ == "__main__":
    canaries = seed()
    print(f"seeded {len(canaries)} customers, {sum(len(c['tokens']) for c in canaries.values())} canary tokens")
