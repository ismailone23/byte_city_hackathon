"""End-to-end benchmark against a deployed service, with the real LLM compiler and a cold cache.

Every night gets the 12 held-out rules of tests/compiler_cases.json (none are in the prompt), made
uncached with a per-run whitespace nonce, and ~40 seeded events aimed at those rules' boundaries.
Expected answers come from our engine fed the hand-written correct rules, so any mistranslation that
changes a decision, reason, balance or fact is a failure. Exits 1 on any difference.

Usage: python -m scripts.live_bench https://nightwatch.gotiq.co [--nights 5] [--seed 1]
"""

import asyncio
import copy
import json
import random
import sys
import time
import uuid
from pathlib import Path

import httpx

from nightwatch.night import Night, build_ruleset
from scripts.check_compiler import KNOWN

ROOT = Path(__file__).parent.parent
GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "error")
CUSTOMERS = {
    "C-1": {"segment": "SALARIED", "age_band": "26-35", "last_active_days": 1, "avg_monthly_out": 30000},
    "C-2": {"segment": "ELDERLY", "age_band": "60+", "last_active_days": 3, "avg_monthly_out": 8000},
    "C-3": {"segment": "BUSINESS", "age_band": "46-59", "last_active_days": 200, "avg_monthly_out": 1000},
    "C-4": {"segment": "STUDENT", "age_band": "18-25", "last_active_days": 0, "avg_monthly_out": 0},
}


def ruleset(nonce):
    cases = json.loads((ROOT / "tests" / "compiler_cases.json").read_text("utf-8"))
    rules, oracle = [], {}
    for i, case in enumerate(cases, 1):
        rid = f"R{i:02d}"
        rules.append({"id": rid, "priority": i * 10, "enabled": True, "text": case["text"] + nonce})
        want = copy.deepcopy(case["expect"])
        if case.get("expect_fact_not_in_table"):
            want["when"]["fact"] = "f.failed_logins_50m"  # undefined: reads as missing
        oracle[rid] = want
    return {"version": "bench", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}, oracle


def customer(cid):
    return {"id": cid, "account_age_days": 900, "home_geo": "Dhaka", **CUSTOMERS[cid]}


def events(sid, rs, rng):
    accounts = [{"account_id": f"A-{c[2:]}", "customer_id": c, "balance": 400000} for c in CUSTOMERS]
    out = [
        {
            "type": "SESSION_START",
            "config": {
                "night_start": "2026-12-10T22:30:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 3,
                "gap_timeout_ms": 1500,
                "accounts": accounts,
                "rules": rs,
            },
        }
    ]
    amounts = [50, 100, 101, 499, 500, 3000, 20000, 20001, 50000, 100001]
    memos = ["invest bonus", "LOTTERY win", "পুরস্কার", "rent", None, "bKash Agent fee"]
    for _ in range(40):
        cid = rng.choice(list(CUSTOMERS))
        cust, acct = customer(cid), f"A-{cid[2:]}"
        kind = rng.choices(
            [
                "TRANSFER",
                "CARD_TXN",
                "LOGIN",
                "SIM_SWAP",
                "PASSWORD_RESET",
                "MFS_CASHOUT",
                "SALARY_CREDIT",
                "VERDICT",
            ],
            [8, 5, 3, 1, 1, 2, 1, 1],
        )[0]
        if kind == "TRANSFER":
            internal = rng.random() < 0.15
            to = (
                rng.choice([a["account_id"] for a in accounts if a["account_id"] != acct])
                if internal
                else "X-9"
            )
            e = {
                "type": "TRANSFER",
                "customer": cust,
                "account_id": acct,
                "amount": rng.choice(amounts),
                "rail": "INTERNAL" if internal else rng.choice(["NPSB", "BEFTN", "RTGS"]),
                "device_id": f"D-{cid}",
                "geo": rng.choice(["Dhaka", "Rajshahi"]),
                "counterparty": {
                    "account_id": to,
                    "bank": "B",
                    "name": "N",
                    "first_seen": rng.choice([None, "2026-01-05"]),
                },
            }
            memo = rng.choice(memos)
            if memo is not None:
                e["memo"] = memo
        elif kind == "CARD_TXN":
            e = {
                "type": "CARD_TXN",
                "customer": cust,
                "account_id": acct,
                "amount": rng.choice(amounts[:6]),
                "card_id": f"K-{cid}",
                "merchant": {"id": "M", "category": "GROCERY", "country": rng.choice(["BD", "US"])},
                "entry_mode": rng.choice(["ONLINE", "POS"]),
            }
        elif kind == "LOGIN":
            e = {
                "type": "LOGIN",
                "customer": cust,
                "device_id": f"D-{cid}",
                "geo": "Dhaka",
                "success": rng.random() < 0.4,
            }
        elif kind == "SIM_SWAP":
            e = {"type": "SIM_SWAP", "customer": cust}
        elif kind == "PASSWORD_RESET":
            e = {
                "type": "PASSWORD_RESET",
                "customer": cust,
                "device_id": "D",
                "method": rng.choice(["CALL_CENTER", "SMS_OTP"]),
            }
        elif kind == "MFS_CASHOUT":
            e = {
                "type": "MFS_CASHOUT",
                "customer": cust,
                "account_id": acct,
                "amount": rng.choice(amounts),
                "agent_id": "G",
                "geo": "Dhaka",
            }
        elif kind == "SALARY_CREDIT":
            e = {
                "type": "SALARY_CREDIT",
                "customer": cust,
                "account_id": acct,
                "amount": 5000,
                "source": "ACME",
            }
        else:
            e = {
                "type": "ANALYST_VERDICT",
                "ref_seq": rng.randint(2, len(out)),
                "verdict": rng.choice(["FRAUD", "LEGIT"]),
            }
        out.append(e)
    out.append({"type": "SESSION_END"})
    stamped = []
    for seq, e in enumerate(out, 1):
        stamped.append({"session_id": sid, "seq": seq, "ts": None, "received_at": None, **e})
    minute = 22 * 60 + 30  # ts strictly increases with seq; 2 minutes apart keeps windows busy
    for e in stamped:
        e["ts"] = e["received_at"] = f"2026-12-10T{minute // 60:02d}:{minute % 60:02d}:00+06:00"
        minute += 2
    return stamped


def expected(evs, oracle):
    night = Night(evs[0]["config"])
    out = []
    for e in evs:
        rs = build_ruleset(e["config"]["rules"], oracle) if e["type"] == "SESSION_START" else None
        out.append(night.process(e, rs))
    return out


def graded(status, body):
    g = {k: body.get(k) for k in GRADED}
    g["status"] = status
    g["facts"] = {k: v for k, v in (body.get("facts") or {}).items() if k in KNOWN}
    return g


async def run_night(client, n, nonce, seed):
    rs, oracle = ruleset(nonce + " " * n)  # distinct texts per night too: every night compiles cold
    evs = events(f"bench-{uuid.uuid4().hex[:8]}-{n}", rs, random.Random(seed * 100 + n))
    want = expected(copy.deepcopy(evs), oracle)
    diffs, times = [], []
    for e, (status, body) in zip(evs, want):
        t0 = time.monotonic()
        r = await client.post("/decide", json=e)
        times.append((time.monotonic() - t0, e["type"]))
        got, exp = graded(r.status_code, r.json()), graded(status, body)
        if got != exp:
            diffs.append((e["seq"], e["type"], {k: (exp[k], got[k]) for k in exp if exp[k] != got[k]}))
    return diffs, times, evs


async def main(base, nights, seed):
    nonce = "".join(random.Random().choices([" ", "\t"], k=16))  # fresh per run: nothing cached
    async with httpx.AsyncClient(base_url=base, timeout=15) as client:
        rev = (await client.get("/version")).json()
        t0 = time.monotonic()
        results = await asyncio.gather(*(run_night(client, n, nonce, seed) for n in range(nights)))
        wall = time.monotonic() - t0
    total = sum(len(evs) for _, _, evs in results)
    bad = 0
    for n, (diffs, times, evs) in enumerate(results):
        slowest = max(times)
        money = [e for e in evs if "amount" in e]
        print(
            f"night {n}: {len(evs) - len(diffs)}/{len(evs)} responses match "
            f"({len(money)} money events), slowest {slowest[0]:.2f}s ({slowest[1]})"
        )
        for d in diffs[:5]:
            print("   DIFF seq", d[0], d[1], json.dumps(d[2])[:400])
        bad += len(diffs)
    Path("bench_diffs.json").write_text(
        json.dumps([r[0] for r in results], ensure_ascii=False, indent=1), "utf-8"
    )  # full diffs, per night
    allt = [t for _, times, _ in results for t, _ in times]
    print(
        f"revision {rev.get('revision', '?')[:7]} | {nights} nights x {len(evs[0]['config']['rules']['rules'])} uncached rules | {total} requests in "
        f"{wall:.1f}s | max latency {max(allt):.2f}s | {total - bad}/{total} match"
    )
    return bad


if __name__ == "__main__":
    args = sys.argv[1:]
    opt = lambda k, d: int(args[args.index(k) + 1]) if k in args else d
    sys.exit(1 if asyncio.run(main(args[0], opt("--nights", 5), opt("--seed", 1))) else 0)
