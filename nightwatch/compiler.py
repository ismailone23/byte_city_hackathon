"""English rule text -> compiled rule (RL §1.1), via an OpenAI model with strict structured outputs.

Compilation is cached per exact text for the life of the process: the first translation of a text is
the one used from then on, which keeps answers deterministic.
"""

import asyncio
import json
import os
import random
import re
from pathlib import Path

from nightwatch.facts import FEATURES
from nightwatch.rules import facts_read

MODEL = os.environ.get("NW_MODEL", "gpt-6-luna")
EFFORT = os.environ.get("NW_REASONING_EFFORT", "none")
# Start a second identical call if the first is slow. A late compile leaves payments on the old rules,
# so we spend a little more on API calls to avoid that.
HEDGE_S = float(os.environ.get("NW_HEDGE_S", "2.5"))
# Payments never wait for a compile past their own deadline; this only bounds the retries.
COMPILE_BUDGET_S = float(os.environ.get("NW_COMPILE_BUDGET_S", "25"))
# Keep this high: queued compiles leave a night's payments on its default rules until they finish.
# Overloaded (5xx) responses are retried in _call, so the cap is only a safety valve.
MAX_INFLIGHT = int(os.environ.get("NW_MAX_INFLIGHT", "200"))
RETRIES = 8
PROMPT = (Path(__file__).parent / "prompt.md").read_text("utf-8")

OPS = ["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"]
DECISIONS = ["APPROVE", "HOLD", "DECLINE"]
REASONS = [
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
]

_SCALAR = [{"type": "integer"}, {"type": "string"}, {"type": "boolean"}, {"type": "null"}]


def _obj(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_COND = {"$ref": "#/$defs/cond"}
SCHEMA = {
    **_obj(
        {
            "when": _COND,
            "decision": {"type": "string", "enum": DECISIONS},
            "reason": {"type": "string", "enum": REASONS},
            "freeze": {"type": "boolean"},
            "stop": {"type": "boolean"},
        }
    ),
    "$defs": {
        "cond": {
            "anyOf": [
                _obj(
                    {
                        "fact": {"type": "string"},
                        "op": {"type": "string", "enum": OPS},
                        "value": {"anyOf": _SCALAR + [{"type": "array", "items": {"anyOf": _SCALAR}}]},
                    }
                ),
                _obj({"all": {"type": "array", "items": _COND}}),
                _obj({"any": {"type": "array", "items": _COND}}),
                _obj({"not": _COND}),
            ]
        }
    },
}

_client = None
_cache: dict[str, asyncio.Task] = {}


def _openai():
    global _client
    if _client is None:
        from openai import AsyncOpenAI

        _client = AsyncOpenAI(max_retries=0)
    return _client


def _check(cond):
    """Shape check of a condition tree (the schema already guarantees most of it)."""
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")):
            _check(c)
    elif "not" in cond:
        _check(cond["not"])
    elif cond.get("op") not in OPS or not isinstance(cond.get("fact"), str):
        raise ValueError(f"bad leaf {cond}")


# Spelling variants of count features, by window. The English for "failed logins in the 25 minutes
# before" can only mean f.failed_25m, so a variant name is renamed; a window with no keyword (50) is
# left alone and reads as missing, as the desk intends.
_FAMILIES = [
    (
        r"f\.(?:out_count|out_cnt)_(\d+)m",
        {
            10: "f.out_count_10m",
            15: "f.out_count_15m",
            20: "f.out_count_20m",
            25: "f.out_count_25m",
            30: "f.out_count_30m",
            60: "f.out_cnt_60m",
        },
    ),
    (
        r"f\.(?:failed_logins|failed)_(\d+)m",
        {
            20: "f.failed_logins_20m",
            25: "f.failed_25m",
            30: "f.failed_logins_30m",
            45: "f.failed_logins_45m",
            60: "f.failed_logins_60m",
        },
    ),
    (
        r"f\.card(?:_cnt|_count|_txn)?_(\d+)m",
        {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"},
    ),
]


def canonical_fact(name: str) -> str:
    for pattern, by_window in _FAMILIES:
        m = re.fullmatch(pattern, name)
        if m and int(m.group(1)) in by_window:
            return by_window[int(m.group(1))]
    return name


_PLAIN_TYPES = {
    "login": "LOGIN",
    "device change": "DEVICE_CHANGE",
    "sim swap": "SIM_SWAP",
    "password reset": "PASSWORD_RESET",
    "beneficiary add": "BENEFICIARY_ADD",
    "transfer": "TRANSFER",
    "mfs cash-out": "MFS_CASHOUT",
    "card payment": "CARD_TXN",
    "bill payment": "BILL_PAY",
    "salary credit": "SALARY_CREDIT",
    "incoming remittance": "REMITTANCE_IN",
    "analyst verdict": "ANALYST_VERDICT",
}
_ENUMS = {
    "event.customer.segment": ["STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"],
    "event.customer.age_band": ["18-25", "26-35", "36-45", "46-59", "60+"],
    "event.rail": ["NPSB", "BEFTN", "RTGS", "INTERNAL"],
    "event.entry_mode": ["ONLINE", "POS"],
    "event.verdict": ["FRAUD", "LEGIT"],
    "event.type": list(_PLAIN_TYPES.values()) + ["SESSION_START", "SESSION_END", "RULES_UPDATE"],
}
_ENUM_LOOKUP = {
    fact: {
        **{v.lower(): v for v in values},
        **({k: v for k, v in _PLAIN_TYPES.items()} if fact == "event.type" else {}),
    }
    for fact, values in _ENUMS.items()
}
EXACT_OPS = {"eq", "neq", "in", "not_in"}


def _enum(lookup, v, quoted):
    """Only case and spaces are forgiven ("expat family" -> EXPAT_FAMILY, "card payment" -> CARD_TXN);
    other punctuation ("N-P-S-B") and any value the text quotes are kept exactly as written."""
    if not isinstance(v, str) or v in quoted:
        return v
    return lookup.get(
        re.sub(r"\s+", " ", v.strip().lower()), lookup.get(re.sub(r"\s+", "_", v.strip().lower()), v)
    )


def canonical_value(fact: str, value, op: str = "eq", text: str = ""):
    """A published enum value in the wrong case ("student") can never match; use the exact enum."""
    lookup = _ENUM_LOOKUP.get(fact)
    if lookup is None or op not in EXACT_OPS:
        return value
    quoted = {a or b for a, b in re.findall(r'"([^"]*)"|\'([^\']*)\'', text)}
    if isinstance(value, list):
        return [_enum(lookup, v, quoted) for v in value]
    return _enum(lookup, value, quoted)


def _canonical(cond, text=""):
    for k in ("all", "any"):
        if k in cond:
            return {k: [_canonical(c, text) for c in cond[k]]}
    if "not" in cond:
        return {"not": _canonical(cond["not"], text)}
    fact = canonical_fact(cond["fact"])
    return {**cond, "fact": fact, "value": canonical_value(fact, cond.get("value"), cond.get("op"), text)}


def to_rule(out: dict, text: str = "") -> dict:
    _check(out["when"])
    out = {**out, "when": _canonical(out["when"], text)}
    if out["decision"] not in DECISIONS or out["reason"] not in REASONS:
        raise ValueError("bad outcome")
    return {
        "when": out["when"],
        "then": {
            "decision": out["decision"],
            "reason": out["reason"],
            "freeze": bool(out["freeze"]) and out["decision"] == "DECLINE",
        },
        "stop": bool(out["stop"]),
    }


def _transient(err) -> bool:
    """Errors that clear by waiting: a per-minute rate limit ("... try again in 53ms"), an overloaded
    or failing backend (5xx), a dropped connection. Credit and spend-limit 429s never clear."""
    from openai import APIConnectionError, APIStatusError, RateLimitError

    if isinstance(err, RateLimitError):
        return "try again in" in str(err)
    return isinstance(err, APIConnectionError) or (isinstance(err, APIStatusError) and err.status_code >= 500)


_slots: dict = {}


def _slot() -> asyncio.Semaphore:
    """At most MAX_INFLIGHT calls at the backend at once (one semaphore per event loop)."""
    loop = asyncio.get_running_loop()
    if loop not in _slots:
        _slots.clear()
        _slots[loop] = asyncio.Semaphore(MAX_INFLIGHT)
    return _slots[loop]


def _retry_after(err) -> float:
    """Seconds to wait on a 429: OpenAI says e.g. 'try again in 53ms' or 'in 1.2s'."""
    m = re.search(r"try again in (\d+(?:\.\d+)?)(ms|s)", str(err))
    if not m:
        return 0.5
    return min(2.0, float(m.group(1)) / (1000 if m.group(2) == "ms" else 1) + 0.05)


async def _call(text: str) -> dict:
    from openai import RateLimitError

    for attempt in range(RETRIES):
        try:
            async with _slot():
                resp = await _openai().responses.create(
                    model=MODEL,
                    instructions=PROMPT,
                    input=f"Rule text:\n{text}",
                    reasoning={"effort": EFFORT},
                    text={
                        "format": {
                            "type": "json_schema",
                            "name": "compiled_rule",
                            "strict": True,
                            "schema": SCHEMA,
                        }
                    },
                )
            break
        except Exception as e:
            if attempt == RETRIES - 1 or not _transient(e):
                raise
            backoff = _retry_after(e) if isinstance(e, RateLimitError) else min(3.0, 0.4 * 2**attempt)
            await asyncio.sleep(backoff * random.uniform(0.75, 1.5))  # jitter spreads a burst out
    rule = to_rule(json.loads(resp.output_text), text)
    problem = suspect(text, rule["when"])
    if problem:
        raise Suspect(rule, problem)
    return rule


class Suspect(ValueError):
    """A well-formed translation that contradicts the text; kept as a last resort."""

    def __init__(self, rule, why):
        super().__init__(why)
        self.rule = rule


def _shape(spec):
    return (spec["types"], spec["key"], spec["window"], spec["agg"], spec["where"])


# Features that differ only in whether the current event counts (f.out_sum_30m / f.out_sum_30m_inc, ...).
_TWINS = {a for a, x in FEATURES.items() for b, y in FEATURES.items() if a != b and _shape(x) == _shape(y)}
_CURRENT = re.compile(r"\b(including|includes|counting)\b[^.;]{0,40}\bthis\b|\bthis one too\b", re.I)
_NOT_CURRENT = re.compile(r"\b(not count\w*|not includ\w*|exclud\w*|without count\w*)\b", re.I)


# Wording that only one fact can express; a translation without it has dropped that clause.
_REQUIRED = [
    (re.compile(r"percent of .{0,40}average monthly", re.IGNORECASE), "txn.amount_pct_of_monthly_avg")
]
_CLAUSE_END = re.compile(r"\.(?:\s|$)|;|, and |, or | and the | or the | and this | and it ")


def _clauses_with_window(text: str, window: int) -> list[str]:
    """The stretch of text from each mention of the window to the end of that clause."""
    out = []
    for m in re.finditer(rf"(?<!\d){window}(?!\d)", text):
        rest = text[m.start() :]
        end = _CLAUSE_END.search(rest)
        out.append(rest[: end.start()] if end else rest)
    return out


def suspect(text: str, when: dict) -> str | None:
    """Catch the model's known slips: a near-duplicate feature with the wrong window, or a twin that is
    wrong about whether the current event counts. The desk always says windows in digits (RL §1.7), so
    the current-event wording is judged in the clause that names the feature's window."""
    read = facts_read(when)
    for pattern, fact in _REQUIRED:
        if pattern.search(text) and fact not in read:
            return f"the text needs {fact}"
    for name in (n for n in read if n in FEATURES):
        spec = FEATURES[name]
        if spec["window"] is not None and not re.search(rf"(?<!\d){spec['window']}(?!\d)", text):
            return f"{name}: window {spec['window']} is not in the text"
        if name in _TWINS:
            clauses = _clauses_with_window(text, spec["window"])
            says = {bool(_CURRENT.search(c)) and not _NOT_CURRENT.search(c) for c in clauses}
            if len(says) == 1 and spec["cur"] != (current := says.pop()):  # clauses disagree: no verdict
                return f"{name}: the text says the current event {'counts' if current else 'does not count'}"
    return None


async def _compile_text(text: str) -> dict:
    """Hedged calls: whenever no call has succeeded for HEDGE_S (slow, failed, malformed or suspect),
    another identical call starts, up to three; the first clean success wins. If every call came back
    suspect, the first suspect translation is used rather than failing. Gives up after COMPILE_BUDGET_S."""
    loop = asyncio.get_running_loop()
    end = loop.time() + COMPILE_BUDGET_S
    calls, errors = {asyncio.ensure_future(_call(text))}, []
    try:
        for stage_end in (loop.time() + HEDGE_S, loop.time() + 2 * HEDGE_S, end):
            while calls:
                done, calls = await asyncio.wait(
                    calls, timeout=max(0.0, stage_end - loop.time()), return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    break
                for t in done:
                    if t.exception() is None:
                        return t.result()
                    errors.append(t.exception())
                    if type(t.exception()).__name__ == "RateLimitError" and not _transient(t.exception()):
                        raise t.exception()  # no credit: more calls can't succeed
            if stage_end != end:
                calls.add(asyncio.ensure_future(_call(text)))
        fallback = next((e.rule for e in errors if isinstance(e, Suspect)), None)
        if fallback is not None:
            return fallback
        raise errors[-1] if errors else TimeoutError("compile budget exceeded")
    finally:
        for t in calls:
            t.cancel()


def compile_text(text: str) -> asyncio.Task:
    """Start (or reuse) compilation of one rule text. Failed tasks are evicted so a later ruleset retries."""
    task = _cache.get(text)
    if task is None or (task.done() and (task.cancelled() or task.exception())):
        task = asyncio.ensure_future(_compile_text(text))
        _cache[text] = task
    return task


def start_ruleset(ruleset: dict) -> asyncio.Future:
    """Start compiling every enabled rule now (on arrival). Resolves to {rule id: compiled rule}."""
    enabled = [r for r in ruleset.get("rules", []) if r.get("enabled")]
    tasks = [compile_text(r["text"]) for r in enabled]

    async def gather():
        results = await asyncio.gather(*tasks)
        return {r["id"]: c for r, c in zip(enabled, results)}

    return asyncio.ensure_future(gather())
