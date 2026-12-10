import asyncio
import copy
import json

import httpx
import pytest

from nightwatch import compiler, sequencer
from nightwatch.app import app, registry
from tests.test_night import NIGHT0_COMPILED, transfer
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
        out = {"malformed": await post(c, b"{nope"),
               "unknown_session": await post(c, of("S-none", EVENTS[2]))}
        await post(c, session("S-1"))
        t = of("S-1", transfer(2, "23:00:00", 100))
        out["unknown_account"] = await post(c, {**t, "account_id": "A-404"})  # 400 does not take seq 2
        out["first"] = await post(c, t)
        out["dup"] = await post(c, t)
        out["mismatch"] = await post(c, {**t, "amount": 101})
        out["bool_vs_int"] = await post(c, {**t, "seq": 3, "amount": 1}), await post(c, {**t, "seq": 3, "amount": True})
        return out

    out = run(go)
    assert out["malformed"] == (400, {"error": "MALFORMED_JSON"})
    assert out["unknown_session"] == (400, {"error": "UNKNOWN_SESSION"})
    assert out["unknown_account"] == (400, {"error": "UNKNOWN_ACCOUNT"})
    assert out["first"][0] == 200 and out["first"] == out["dup"]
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
