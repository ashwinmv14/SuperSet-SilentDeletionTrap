"""Mention disambiguation with claude-haiku-5-5: does a weak mention (first name, "Ms. <last name>") in a text refer
to one of the candidate customers?

Used by the audit (first names, uncaptured hits), the Write Hook (title + last name tagging) and the Verifier
(title + last name residue). The profile and text go only to the model. What we log is the answer (a candidate
customer ID, "none" or "unclear"), a fixed basis code, the requested/served model and the request ID: never text.
No fallback model; a refusal raises JudgeRefusal and is recorded.
"""
import hashlib
import json

from residue import config

JUDGE_MODEL = "claude-haiku-5-5"
BASIS = ["explicit_identifier", "context_matches", "name_only_no_conflict", "different_person", "not_a_person",
         "insufficient_context"]

SYSTEM = ("You check customer-support records (synthetic test data) for mentions of specific customers. You get "
          "candidate customer profiles, a text, and the mention to resolve. Decide whether that mention in the text "
          "refers to one of the candidates. Answer the candidate's customer_id if it does; 'none' if it refers to "
          "someone else, to no person (e.g. a street or a phrase), or to a person who is clearly not a candidate; "
          "'unclear' if the text does not let you decide. If the mention could refer to a candidate and nothing in the "
          "text points to a different person, answer that candidate.")


class JudgeRefusal(RuntimeError):
    pass


class Judge:
    def __init__(self, model: str = JUDGE_MODEL):
        import anthropic
        self.client = anthropic.Anthropic(api_key=config.require_api_key())
        self.model = model
        self.calls: list[dict] = []
        self._cache: dict[str, dict] = {}

    def resolve(self, text: str, mention: str, candidates: list[dict], purpose: str = "judge") -> dict:
        """candidates: dicts with customer_id plus profile fields. Returns {"answer", "basis"}."""
        ids = [c["customer_id"] for c in candidates]
        key = hashlib.sha256(json.dumps([text, mention, candidates], sort_keys=True).encode()).hexdigest()
        if key in self._cache:
            return self._cache[key]
        schema = {"type": "object", "additionalProperties": False, "required": ["answer", "basis"],
                  "properties": {"answer": {"type": "string", "enum": ids + ["none", "unclear"]},
                                 "basis": {"type": "string", "enum": BASIS}}}
        prompt = ("Candidates:\n" + "\n".join(json.dumps(c, sort_keys=True) for c in candidates)
                  + f"\n\nMention to resolve: {mention}\n\nText:\n<<<\n{text}\n>>>")
        resp = self.client.messages.create(
            model=self.model, max_tokens=4000, system=SYSTEM, messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}})
        self.calls.append({"purpose": purpose, "requested_model": self.model, "served_model": resp.model,
                           "stop_reason": resp.stop_reason, "request_id": resp._request_id})
        if resp.stop_reason == "refusal":
            raise JudgeRefusal(f"{purpose}: model {resp.model} refused")
        out = json.loads("".join(b.text for b in resp.content if b.type == "text"))
        self._cache[key] = out
        return out


REFERS_SYSTEM = ("You check customer-support records (synthetic test data) for indirect references to a specific "
                 "customer: mentions without a name or ID, e.g. by order number, place and date, or circumstances. "
                 "You get the customer's profile and event list, and a text. Decide whether the text refers to that "
                 "customer. Answer yes or no, with your confidence in that answer from 0 to 1.")
REFERS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer", "confidence"],
                 "properties": {"answer": {"type": "string", "enum": ["yes", "no"]}, "confidence": {"type": "number"}}}


def _refers(self, text: str, profile: dict, purpose: str = "inferred") -> dict:
    """Given the profile and event list, does the text refer to customer <ID>? Returns {"answer", "confidence",
    "p_refers"} where p_refers = confidence if yes, else 1 - confidence (clamped to 0..1)."""
    key = hashlib.sha256(json.dumps(["refers", text, profile], sort_keys=True).encode()).hexdigest()
    if key in self._cache:
        return self._cache[key]
    prompt = (f"Customer profile and event list:\n{json.dumps(profile, sort_keys=True, indent=1)}\n\n"
              f"Text:\n<<<\n{text}\n>>>\n\n"
              f"Given this profile and event list, does this text refer to customer {profile['customer_id']}? "
              "Answer yes/no with a 0-1 confidence.")
    resp = self.client.messages.create(
        model=self.model, max_tokens=4000, system=REFERS_SYSTEM, messages=[{"role": "user", "content": prompt}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": REFERS_SCHEMA}})
    self.calls.append({"purpose": purpose, "requested_model": self.model, "served_model": resp.model,
                       "stop_reason": resp.stop_reason, "request_id": resp._request_id})
    if resp.stop_reason == "refusal":
        raise JudgeRefusal(f"{purpose}: model {resp.model} refused")
    out = json.loads("".join(b.text for b in resp.content if b.type == "text"))
    c = min(1.0, max(0.0, float(out["confidence"])))
    out = {"answer": out["answer"], "confidence": c, "p_refers": c if out["answer"] == "yes" else 1.0 - c}
    self._cache[key] = out
    return out


Judge.refers = _refers

_default: Judge | None = None


def default() -> Judge:
    global _default
    if _default is None:
        _default = Judge()
    return _default
