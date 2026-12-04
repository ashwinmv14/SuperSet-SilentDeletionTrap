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

## WEBPAGE

Sidebar

Reset world button: restores the clean starting state. Press it before every demo run.
Plant indirect references button: resets, then adds the 3 hidden references to Jane plus 2 decoys.

Chat

Identity dropdown: rep_a, rep_b, rep_c, or any customer. Reps can see the accounts they have access to. A customer can only see their own account.
Each reply shows which model answered.
Say: "The agent is useful, and every answer creates copies."

Lineage graph

Subject dropdown: pick any customer to see their data map. It shows before and after the last erasure.
"Show direct mentions" toggle: off shows the chain of copies; on shows every direct link.
Edge colors: identifier, lineage or inferred. Grey boxes are deleted data.
Hover: the actual content, or "deleted" / "key destroyed."
Say: "Each copy was made from the one before it, and the graph knows which."

Privacy ticket

Ticket type dropdown: ERASE or REVOKE.
For ERASE: a subject (customer) dropdown. For REVOKE: a rep dropdown and an account dropdown.
Method dropdown: M1 (delete the source row), M2 (delete through each store's API), or Residue.
The result lists every artifact with how it was linked, the confidence, the planned action and its state afterwards (present, gone or shredded), plus the verification and the receipt.
Say: "Same request, three methods, and the Verifier checks each one."

Compare methods (if it's finished)

Subject dropdown: defaults to Jane.
Three graphs side by side: green means handled correctly, red means still there, amber means someone else's data was wrongly destroyed.
Say: "The whole benchmark, in one picture."

What do you have?

Subject dropdown: everything linked to a person, counted per store.
Say: "Transparency: show anyone everything we hold about them."

Review queue

Uncertain matches, with Approve and Dismiss buttons.
⚠️ The queued item in the demo is the decoy courier notice, so click Dismiss.
Say: "Uncertain cases aren't deleted automatically. A person decides."

Receipts

The signed receipts, including any items pending human review.
Say: "Audit evidence that a deletion tool like Ketch's could record."

Benchmark

The saved 20-person results, as tables or a chart, labeled with the run file.
