import asyncio
import copy
import json

import httpx
import pytest

from nightwatch import compiler, sequencer
from nightwatch.app import app, registry
from tests.test_night import HOLD_ALL, HOLD_ALL_COMPILED, NIGHT0_COMPILED, transfer
from tests.test_validation import EVENTS, NIGHT0

BY_TEXT = {}
for d in NIGHT0["deliveries"]:
    rules = d["event"].get("rules") or d["event"].get("config", {}).get("rules")
    for r in (rules or {}).get("rules", []):
        BY_TEXT[r["text"]] = NIGHT0_COMPILED[r["id"]]


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    async def fake(text):
        await asyncio.sleep(0.05)
        if text not in BY_TEXT:
            raise RuntimeError("cannot compile")
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", fake)
    monkeypatch.setattr(compiler, "_cache", {})
    registry.sessions.clear()


async def post(client, event):
    body = event if isinstance(event, bytes) else json.dumps(event).encode()
    r = await client.post("/decide", content=body)
    return r.status_code, r.json()


def run(coro_fn):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await coro_fn(c)

    return asyncio.run(go())


def session(sid, gap_ms=1500, capacity=5):
    start = copy.deepcopy(EVENTS[1])
    start["session_id"] = sid
    start["config"]["gap_timeout_ms"] = gap_ms
    start["config"]["hold_capacity_per_hour"] = capacity
    return start


def of(sid, event):
    return {**copy.deepcopy(event), "session_id": sid}


def test_night0_replay_with_out_of_order_wave():
    expected = {d["event"]["seq"]: (d["status"], d["body"]) for d in NIGHT0["deliveries"]}

    async def go(c):
        got = {1: await post(c, EVENTS[1]), 2: await post(c, EVENTS[2])}
        r4, r3 = await asyncio.gather(post(c, EVENTS[4]), post(c, EVENTS[3]))  # seq 4 sent before seq 3
        got.update({3: r3, 4: r4})
        for s in (5, 6, 7):
            got[s] = await post(c, EVENTS[s])
        got["dup6"] = await post(c, EVENTS[6])
        return got

    got = run(go)
    for seq, exp in expected.items():
        assert got[seq] == exp, seq
    assert got["dup6"] == expected[6]


def test_errors_and_duplicates():
    async def go(c):
        out = {
            "malformed": await post(c, b"{nope"),
            "unknown_session": await post(c, of("S-none", EVENTS[2])),
        }
        await post(c, session("S-1"))
        t = of("S-1", transfer(2, "23:00:00", 100))
        out["unknown_account"] = await post(c, {**t, "account_id": "A-404"})  # 400 does not take seq 2
        out["first"] = await post(c, t)
        out["dup"] = await post(c, t)
        out["dup_new_received_at"] = await post(c, {**t, "received_at": "2026-12-10T23:59:59+06:00"})
        out["mismatch"] = await post(c, {**t, "amount": 101})
        out["bool_vs_int"] = (
            await post(c, {**t, "seq": 3, "amount": 1}),
            await post(c, {**t, "seq": 3, "amount": True}),
        )
        return out

    out = run(go)
    assert out["malformed"] == (400, {"error": "MALFORMED_JSON"})
    assert out["unknown_session"] == (400, {"error": "UNKNOWN_SESSION"})
    assert out["unknown_account"] == (400, {"error": "UNKNOWN_ACCOUNT"})
    assert out["first"][0] == 200 and out["first"] == out["dup"] == out["dup_new_received_at"]
    assert out["mismatch"] == (409, {"error": "PAYLOAD_MISMATCH"})
    assert out["bool_vs_int"][1] == (400, {"error": "INVALID_FIELD"})


def test_gap_timeout_then_stale_seq():
    async def go(c):
        await post(c, session("S-gap", gap_ms=200))
        t = lambda seq: of("S-gap", transfer(seq, f"23:0{seq}:00", 100))
        r3 = await post(c, t(3))  # seq 2 never comes: given up after 200 ms
        r2 = await post(c, t(2))  # late copy
        return r3, r2

    r3, r2 = run(go)
    assert r3[0] == 200 and r3[1]["balance_after"] == 79900
    assert r2 == (409, {"error": "STALE_SEQ"})


def test_duplicate_while_waiting_gets_same_answer_and_sessions_are_isolated():
    async def go(c):
        await post(c, session("S-a"))
        await post(c, session("S-b"))
        a3 = of("S-a", transfer(3, "23:03:00", 1000))
        pending = [asyncio.ensure_future(post(c, a3)), asyncio.ensure_future(post(c, a3))]
        await asyncio.sleep(0.05)
        b2 = await post(c, of("S-b", transfer(2, "23:02:00", 5000)))
        a2 = await post(c, of("S-a", transfer(2, "23:02:00", 1000)))
        return await asyncio.gather(*pending), a2, b2

    (x, y), a2, b2 = run(go)
    assert x == y and x[1]["balance_after"] == 78000 and a2[1]["balance_after"] == 79000
    assert b2[1]["balance_after"] == 75000


def test_compile_failure_is_422_and_replayed():
    async def go(c):
        await post(c, session("S-c"))
        bad = of("S-c", EVENTS[5])
        bad["rules"] = copy.deepcopy(bad["rules"])
        bad["rules"]["rules"][1]["text"] = "something the fake compiler cannot read"
        bad["seq"] = 2
        return await post(c, bad), await post(c, bad)

    first, dup = run(go)
    assert first == dup == (422, {"error": "COMPILATION_FAILED"})


def test_money_event_past_deadline_has_no_money_effect(monkeypatch):
    monkeypatch.setattr(sequencer, "DEADLINE_S", 0.1)

    async def go(c):
        start = session("S-d", gap_ms=300)
        await post(c, start)  # SESSION_START compile has its own 0.1 s budget: fake takes 0.05 s
        late = await post(c, of("S-d", transfer(3, "23:03:00", 1000)))  # waits 0.3 s for seq 2: expired
        return late, registry.sessions["S-d"].night.available["A-113"]

    late, balance = run(go)
    assert late[0] == 503 and balance == 80000


def test_release_gate_concurrent_nights_cold_compile_behind_gap(monkeypatch):
    """Gate item 4: a cold-cache RULES_UPDATE stuck behind a missing seq while money events queue,
    in 5 nights at once. Every answer must come well inside 8 s."""

    async def slow(text):
        await asyncio.sleep(2.0)  # cold compile
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", slow)

    async def night(c, sid):
        t0 = asyncio.get_running_loop().time()
        await post(c, session(sid))
        update = {**of(sid, EVENTS[5]), "seq": 3}
        burst = [of(sid, transfer(s, f"23:{10 + s}:00", 100)) for s in range(4, 34)]  # rush of 30
        results = await asyncio.gather(post(c, update), *(post(c, e) for e in burst))  # seq 2 never comes
        return asyncio.get_running_loop().time() - t0, results

    async def go(c):
        return await asyncio.gather(*(night(c, f"S-load-{i}") for i in range(5)))

    for elapsed, results in run(go):
        assert elapsed < 7.0
        assert results[0] == (
            200,
            {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []},
        )
        assert all(status == 200 for status, _ in results)
        assert results[-1][1]["balance_after"] == 80000 - 30 * 100


def test_late_rules_update_never_costs_queued_payments(monkeypatch):
    """A RULES_UPDATE whose compile outlives its deadline is ACKed in time. Payments queued behind it
    get timely decisions on the rules in force; once compiled, the new rules apply."""
    monkeypatch.setattr(sequencer, "DEADLINE_S", 1.0)
    monkeypatch.setattr(sequencer, "LATE_MARGIN_S", 0.2)
    hold_all = {**HOLD_ALL, "version": "late", "rules": [{**HOLD_ALL["rules"][0], "text": "late text"}]}
    BY_TEXT["late text"] = HOLD_ALL_COMPILED["H"]

    async def call(text):
        await asyncio.sleep(2.5 if text == "late text" else 0.01)  # longer than two payment deadlines
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", call)

    async def go(c):
        loop = asyncio.get_running_loop()
        await post(c, session("S-late"))
        update = {**of("S-late", EVENTS[5]), "seq": 2, "rules": hold_all}
        t0 = loop.time()
        burst = [post(c, update)] + [post(c, of("S-late", transfer(s, f"23:1{s}:00", 100))) for s in (3, 4)]
        first = await asyncio.gather(*burst)
        took = loop.time() - t0
        await asyncio.sleep(2.0)  # compile finishes
        after = await post(c, of("S-late", transfer(5, "23:15:00", 100)))
        dup = await post(c, update)
        return first, took, after, dup

    (update, p3, p4), took, after, dup = run(go)
    assert (
        update
        == dup
        == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    )
    assert took < 1.0 + 0.1  # every request answered inside its own deadline
    assert p3[0] == p4[0] == 200  # not 503: decided in time on the previous rules (Night 0 R-1)
    assert (p3[1]["decision"], p4[1]["balance_after"]) == ("APPROVE", 79800)
    assert (after[1]["decision"], after[1]["matched_rules"]) == ("HOLD", ["H"])  # new rules in force


def test_late_session_start_uses_default_until_compiled(monkeypatch):
    monkeypatch.setattr(sequencer, "DEADLINE_S", 0.3)
    monkeypatch.setattr(sequencer, "LATE_MARGIN_S", 0.1)

    async def slow(text):
        await asyncio.sleep(0.6)
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", slow)

    async def go(c):
        start = await post(c, session("S-late2"))
        pay = await post(c, of("S-late2", transfer(2, "23:00:00", 100)))
        return start, pay

    start, pay = run(go)
    assert start[0] == 200 and pay[0] == 200 and pay[1]["matched_rules"] == []


def test_gap_revealed_during_a_late_compile_shortens_the_wait(monkeypatch):
    """Teammate's repro: slow RULES_UPDATE at seq 2, seq 3 never sent, payment seq 4 arrives 50 ms into the
    compile. The compile wait must shrink to leave room for seq 3's gap timeout."""
    monkeypatch.setattr(sequencer, "DEADLINE_S", 2.0)
    monkeypatch.setattr(sequencer, "LATE_MARGIN_S", 0.2)
    BY_TEXT["slow text"] = HOLD_ALL_COMPILED["H"]
    slow_rules = {**HOLD_ALL, "rules": [{**HOLD_ALL["rules"][0], "text": "slow text"}]}

    async def call(text):
        await asyncio.sleep(5 if text == "slow text" else 0.01)
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", call)

    async def go(c):
        loop = asyncio.get_running_loop()
        await post(c, session("S-gap-late", gap_ms=800))
        update = asyncio.ensure_future(
            post(c, {**of("S-gap-late", EVENTS[5]), "seq": 2, "rules": slow_rules})
        )
        await asyncio.sleep(0.05)
        t0 = loop.time()
        payment = await post(c, of("S-gap-late", transfer(4, "23:30:00", 100)))
        return await update, payment, loop.time() - t0

    update, payment, took = run(go)
    assert update[0] == 200
    assert payment[0] == 200 and payment[1]["balance_after"] == 79900  # decided and debited, not 503
    assert took < 2.0


def test_extra_rail_field_on_a_bill_payment_is_just_data():
    """An unlisted rail: "INTERNAL" on a BILL_PAY must not trigger internal-transfer logic (was a 500)."""
    bill = transfer(2, "23:30:00", 700)
    for k in ("counterparty", "rail", "memo"):
        bill.pop(k, None)
    bill.update(type="BILL_PAY", biller_category="ELECTRICITY")

    async def go(c):
        out = []
        for sid, extra in (("S-bill", {}), ("S-bill-rail", {"rail": "INTERNAL"})):
            await post(c, session(sid))
            out.append(await post(c, of(sid, {**bill, **extra})))
        return out

    plain, with_rail = run(go)
    assert plain[0] == 200 and plain == with_rail
