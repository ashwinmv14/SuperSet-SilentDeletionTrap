# SuperSet-SilentDeletionTrap

1. HMAC: a keyed fingerprint, used for pseudonymous IDs.

What it is: a one-way function that takes a customer ID plus a secret key and produces a fixed fingerprint. HMAC(key, "C001") gives 13d5e5c51759…
Why you use it: the Neo4j graph stores only the fingerprint, never "C001" or Jane's name. If someone stole the graph, they'd see the structure ("this subject has 13 copies") but not who the subject is.
Properties: it's one-way, so you can't recover "C001" from the fingerprint. It's consistent, so the same ID always gives the same fingerprint, which is how Residue finds Jane's node. And it needs the key, so without the key nobody can even compute the fingerprint for a guessed ID.
One line for judges: "The graph is pseudonymized: it knows how data flows, not whose data it is."
If they push: pseudonymized data still counts as personal data under GDPR, because whoever holds the key can link it back. That's why Residue removes the subject's node after erasure and keeps only a minimal receipt.

2. Fernet: real encryption, used for crypto-shredding traces.

Each customer's personal fields in the traces are encrypted with their own key.
Traces can't be edited (they're append-only), so to erase Jane, Residue destroys her key. Her trace fields become permanently unreadable. That's crypto-shredding.

3. Ed25519: a digital signature, used for receipts.

Each receipt is signed, so anyone can check it hasn't been altered since it was issued. Change one byte and verification fails.
