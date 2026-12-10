"""Condition evaluation (RL §1.3–1.4) and the combination of matched rules."""

import unicodedata

MISSING = None  # missing and null are the same thing to every operator (RL §1.4)

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _jtype(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    return type(v).__name__


def _same(a, b):
    """JSON equality: booleans are never numbers, so True != 1."""
    return _jtype(a) == _jtype(b) and a == b


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def compare(fact, op, value):
    if op == "is_missing":
        return fact is None
    if fact is None:  # every other operator is false on missing, including neq / not_in
        return False
    if op in ("eq", "neq"):
        if _jtype(fact) != _jtype(value):
            return False
        return (fact == value) == (op == "eq")
    if op in ("gt", "gte", "lt", "lte"):
        if _jtype(fact) != "number" or _jtype(value) != "number":
            return False
        return {"gt": fact > value, "gte": fact >= value, "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_same(fact, v) for v in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(isinstance(v, str) and _norm(v) in f for v in value)
    return False


def evaluate(cond, get_fact):
    """cond: compiled condition tree; get_fact(name) -> value or None."""
    if "all" in cond:
        return all(evaluate(c, get_fact) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, get_fact) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], get_fact)
    return compare(get_fact(cond["fact"]), cond["op"], cond.get("value"))


def facts_read(cond, out=None):
    """Fact names a condition reads, in first-seen order."""
    out = [] if out is None else out
    for key in ("all", "any"):
        if key in cond:
            for c in cond[key]:
                facts_read(c, out)
            return out
    if "not" in cond:
        return facts_read(cond["not"], out)
    if cond["fact"] not in out:
        out.append(cond["fact"])
    return out


def run_rules(rules, default, get_fact):
    """rules: enabled compiled rules, already in evaluation order.

    Returns (decision, reason_codes, matched rules). Organizer clarification (10 Dec): the strictest
    decision wins (DECLINE > HOLD > APPROVE) and reason_codes come only from matched rules with that
    decision; they keep evaluation order, deduplicated, NONE dropped when another reason is present.
    """
    matched = []
    for rule in rules:
        if evaluate(rule["when"], get_fact):
            matched.append(rule)
            if rule["stop"]:
                break
    if not matched:
        return default["decision"], [default["reason"]], []
    decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
    reasons = list(dict.fromkeys(r["then"]["reason"] for r in matched if r["then"]["decision"] == decision))
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    return decision, reasons, matched
