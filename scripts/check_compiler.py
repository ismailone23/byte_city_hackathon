"""Live check of the LLM compiler on held-out rules (needs OPENAI_API_KEY).

Usage: python -m scripts.check_compiler [--nights N]   (N parallel copies to measure cold-cache load)
"""

import asyncio
import json
import sys
import time
from pathlib import Path

from nightwatch import compiler
from nightwatch.facts import FEATURES

ROOT = Path(__file__).parent.parent
KNOWN = set(FEATURES) | {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def strip_type(cond):
    """Drop event.type leaves and unwrap single-child groups (a redundant type check is harmless)."""
    for k in ("all", "any"):
        if k in cond:
            kids = [strip_type(c) for c in cond[k] if c.get("fact") != "event.type"]
            return kids[0] if len(kids) == 1 else {k: kids}
    if "not" in cond:
        return {"not": strip_type(cond["not"])}
    return cond


def ok(case, got):
    exp = case["expect"]
    if case.get("expect_fact_not_in_table"):
        return (
            got["when"]["fact"] not in KNOWN
            and {**got["when"], "fact": "*"} == exp["when"]
            and got["then"] == exp["then"]
            and got["stop"] == exp["stop"]
        )
    if case.get("event_type_optional"):
        got, exp = {**got, "when": strip_type(got["when"])}, {**exp, "when": strip_type(exp["when"])}
    return got == exp


async def main(nights):
    cases = json.loads((ROOT / "tests" / "compiler_cases.json").read_text("utf-8"))
    night0 = json.loads((ROOT / "problem_set" / "Night_Watch_Night_0.json").read_text("utf-8"))
    r2 = night0["deliveries"][4]["event"]["rules"]["rules"]
    t0 = time.monotonic()
    # cold cache under load: every "night" asks for every text at once (the cache dedupes in-process,
    # so use distinct whitespace per night to force real calls)
    tasks = [[compiler.compile_text(c["text"] + " " * n) for c in cases] for n in range(nights)]
    results = await asyncio.gather(*(t for ts in tasks for t in ts), return_exceptions=True)
    elapsed = time.monotonic() - t0
    passed, wrong = 0, {}
    for i, got in enumerate(results):
        case = cases[i % len(cases)]
        good = not isinstance(got, Exception) and ok(case, got)
        passed += good
        if not good:
            wrong.setdefault(case["text"][:80], []).append(
                repr(got) if isinstance(got, Exception) else json.dumps(got)
            )
    for text, gots in wrong.items():
        print(f"FAIL x{len(gots)}: {text}\n  got: {gots[0][:300]}")
    print(
        f"held-out: {passed}/{len(results)} correct | {nights} rounds x {len(cases)} rules in {elapsed:.1f}s"
    )
    got = await compiler.start_ruleset({"rules": r2})
    print("night0 R-2:", json.dumps(got))


if __name__ == "__main__":
    n = int(sys.argv[sys.argv.index("--nights") + 1]) if "--nights" in sys.argv else 1
    asyncio.run(main(n))
