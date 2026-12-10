"""English rule text -> compiled rule (RL §1.1), via GPT-5.4 mini with strict structured outputs.

Compilation is cached per exact text for the life of the process: the first translation of a text is
the one used from then on, which keeps answers deterministic.
"""

import asyncio
import json
import os
from pathlib import Path

MODEL = os.environ.get("NW_MODEL", "gpt-5.4-mini")
EFFORT = os.environ.get("NW_REASONING_EFFORT", "none")
HEDGE_S = float(os.environ.get("NW_HEDGE_S", "2.5"))
COMPILE_BUDGET_S = float(os.environ.get("NW_COMPILE_BUDGET_S", "10"))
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


def to_rule(out: dict) -> dict:
    _check(out["when"])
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


async def _call(text: str) -> dict:
    resp = await _openai().responses.create(
        model=MODEL,
        instructions=PROMPT,
        input=f"Rule text:\n{text}",
        reasoning={"effort": EFFORT},
        text={"format": {"type": "json_schema", "name": "compiled_rule", "strict": True, "schema": SCHEMA}},
    )
    return to_rule(json.loads(resp.output_text))


async def _compile_text(text: str) -> dict:
    """Hedged call: if the first call hasn't succeeded within HEDGE_S (slow, failed or malformed), an
    identical second call starts and the first success wins. Gives up after COMPILE_BUDGET_S."""
    loop = asyncio.get_running_loop()
    end = loop.time() + COMPILE_BUDGET_S
    calls, errors = {asyncio.ensure_future(_call(text))}, []
    try:
        for stage_end in (loop.time() + HEDGE_S, end):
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
            if stage_end != end:
                calls.add(asyncio.ensure_future(_call(text)))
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
