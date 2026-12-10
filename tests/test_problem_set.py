"""Problem-set clauses the hidden nights will grade but Night 0 never exercises.

Every test cites the PDF clause it protects: PS = Problem Statement, RL = Rule Language.
"""

import asyncio

import pytest

from nightwatch import compiler, sequencer
from nightwatch.facts import Facts
from nightwatch.rules import compare
from tests.test_night import HOLD_ALL, HOLD_ALL_COMPILED, start, transfer
from tests.test_sequencer import BY_TEXT, EVENTS, of, post, run, session
from tests.test_validation import code, mutate

CUSTOMER = EVENTS[6]["customer"]
ACCOUNTS = [
    {"account_id": "A-113", "customer_id": "C-113", "balance": 80000},
    {"account_id": "A-200", "customer_id": "C-200", "balance": 0},
]
NO_RULES = {"version": "x", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}


def ruleset(*rules):
    """(id, compiled rule, enabled) -> (raw ruleset, compiled map) in priority order of the arguments."""
    raw = {
        **NO_RULES,
        "rules": [{"id": r, "priority": i, "enabled": e, "text": r} for i, (r, _, e) in enumerate(rules)],
    }
    return {"rules": raw}, {r: c for r, c, _ in rules}


def rule(decision, reason, when, freeze=False, stop=False):
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


ALWAYS = {"all": []}


def verdict(seq, ref, v, ts="23:30:00"):
    return {
        "seq": seq,
        "type": "ANALYST_VERDICT",
        "ts": f"2026-12-10T{ts}+06:00",
        "ref_seq": ref,
        "verdict": v,
    }


def cashout(seq, ts, amount, **kw):
    return {
        "seq": seq,
        "type": "MFS_CASHOUT",
        "ts": f"2026-12-10T{ts}+06:00",
        "customer": CUSTOMER,
        "account_id": "A-113",
        "amount": amount,
        "agent_id": "G-1",
        "geo": "Rajshahi",
        **kw,
    }


# --- ledger (PS §10.1, §10.4) ---


def test_approved_internal_transfer_credits_receiver_at_once_even_if_frozen():
    night = start({"accounts": ACCOUNTS}, {"rules": NO_RULES}, {})
    night.frozen.add("A-200")  # money in is never blocked by a freeze (PS §10.5)
    _, b = night.process(transfer(2, "23:00:00", 300, rail="INTERNAL", to="A-200"))
    assert (b["decision"], b["balance_after"]) == ("APPROVE", 79700)
    assert night.available["A-200"] == 300


def test_fraud_on_held_internal_transfer_releases_sender_and_never_credits_receiver():
    night = start({"accounts": ACCOUNTS}, {"rules": HOLD_ALL}, HOLD_ALL_COMPILED)
    night.process(transfer(2, "23:00:00", 300, rail="INTERNAL", to="A-200"))
    night.process(verdict(3, 2, "FRAUD"))
    assert night.available == {"A-113": 80000, "A-200": 0}
    assert night.fraud_payees == {"A-200"}


def test_verdicts_without_an_open_hold_move_no_money():
    night = start({"hold_capacity_per_hour": 5}, {"rules": NO_RULES}, {})
    night.process(transfer(2, "23:00:00", 1000))  # APPROVE
    night.process(EVENTS[2] | {"seq": 3})  # a LOGIN: not a money event
    before = dict(night.available)
    for seq, ref in [(4, 2), (5, 3), (6, 99)]:  # approved, non-money, still in the future
        night.process(verdict(seq, ref, "LEGIT"))
        night.process(verdict(seq + 10, ref, "FRAUD"))
    assert night.available == before


def test_fraud_verdict_marks_payee_whatever_was_decided_but_only_for_transfers():
    rs, compiled = ruleset(
        ("D", rule("DECLINE", "MULE_ACTIVITY", {"fact": "event.amount", "op": "gte", "value": 5000}), True),
        (
            "H",
            rule("HOLD", "MULE_ACTIVITY", {"fact": "event.type", "op": "eq", "value": "MFS_CASHOUT"}),
            True,
        ),
    )
    night = start({"hold_capacity_per_hour": 5}, rs, compiled)
    assert night.process(transfer(2, "23:00:00", 5000, to="X-9"))[1]["decision"] == "DECLINE"
    night.process(cashout(3, "23:01:00", 100))  # HOLD, not a transfer
    night.process(transfer(4, "23:02:00", 10, to="X-LEGIT"))
    night.process(verdict(5, 2, "FRAUD"))  # declined transfer: payee still confirmed
    night.process(verdict(6, 3, "FRAUD"))  # cash-out: released, but there is no payee
    night.process(verdict(7, 4, "LEGIT"))  # LEGIT never marks
    assert night.fraud_payees == {"X-9"}
    assert night.available["A-113"] == 80000 - 10
    # every later transfer to that payee reads confirmed_fraud = true (RL §2)
    later = transfer(8, "23:10:00", 1, to="X-9")
    assert (
        Facts(later, night.history, night.available, night.fraud_payees).get("counterparty.confirmed_fraud")
        is True
    )


def test_frozen_is_checked_before_funds_and_holds_reserve_balance():
    night = start({"hold_capacity_per_hour": 5}, {"rules": HOLD_ALL}, HOLD_ALL_COMPILED)
    assert night.process(transfer(2, "23:00:00", 70000))[1]["balance_after"] == 10000  # HOLD reserves
    _, b = night.process(transfer(3, "23:01:00", 10001))
    assert (b["decision"], b["reason_codes"], b["matched_rules"], b["actions"]) == (
        "DECLINE",
        ["INSUFFICIENT_FUNDS"],
        [],
        [],
    )
    night.frozen.add("A-113")
    assert night.process(transfer(4, "23:02:00", 999999))[1]["reason_codes"] == ["ACCOUNT_FROZEN"]


# --- pipeline step 6: freeze (PS §10.2) ---


def test_freeze_needs_a_matched_decline_rule_with_freeze():
    no_freeze, c1 = ruleset(("D", rule("DECLINE", "MULE_ACTIVITY", ALWAYS), True))
    night = start(
        {}, {"rules": {**no_freeze["rules"], "default": {"decision": "DECLINE", "reason": "NONE"}}}, c1
    )
    assert night.process(transfer(2, "23:00:00", 1))[1]["actions"] == []
    night = start({}, {"rules": {**NO_RULES, "default": {"decision": "DECLINE", "reason": "NONE"}}}, {})
    assert night.process(transfer(2, "23:00:00", 1))[1]["actions"] == []  # default DECLINE never freezes
    both, c2 = ruleset(
        ("D", rule("DECLINE", "MULE_ACTIVITY", ALWAYS), True),
        ("F", rule("DECLINE", "ACCOUNT_TAKEOVER", ALWAYS, freeze=True), True),
    )
    night = start({}, both, c2)
    b = night.process(transfer(2, "23:00:00", 1))[1]
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-113"}] and "A-113" in night.frozen


# --- facts in the response (PS §8.2) ---


def test_facts_skip_disabled_rules_and_event_fields_and_null_unknown_names():
    rs, compiled = ruleset(
        (
            "A",
            rule(
                "HOLD",
                "NONE",
                {
                    "all": [
                        {"fact": "event.amount", "op": "gt", "value": 0},
                        {"fact": "f.risk_score", "op": "gt", "value": 5},
                        {"fact": "txn.hour", "op": "gte", "value": 0},
                    ]
                },
            ),
            True,
        ),
        ("B", rule("HOLD", "NONE", {"fact": "f.out_sum_60m", "op": "gt", "value": 0}), False),
    )
    b = start({}, rs, compiled).process(transfer(2, "23:00:00", 1))[1]
    assert b["facts"] == {"f.risk_score": None, "txn.hour": 23}


# --- keyword table (RL §2): the features Night 0 never reads, with their traps ---


def _ev(etype, minute, customer=CUSTOMER, **fields):
    return {"type": etype, "ts": f"2026-12-10T23:{minute:02d}:00+06:00", "customer": customer, **fields}


C2 = {**CUSTOMER, "id": "C-2"}
MERCHANT = {"id": "m", "category": "G", "country": "BD"}


def _cp(acct, first_seen=None):
    return {"account_id": acct, "bank": "b", "name": "n", "first_seen": first_seen}


HISTORY = [
    _ev("BENEFICIARY_ADD", 0, beneficiary={"account_id": "X-9", "bank": "b", "name": "n"}),
    _ev("DEVICE_CHANGE", 1, old_device_id="D-0", new_device_id="D-1"),
    _ev("PASSWORD_RESET", 2, device_id="D-1", method="CALL_CENTER"),
    _ev("LOGIN", 3, device_id="D-1", geo="Dhaka", success=True),
    _ev("LOGIN", 4, customer=C2, device_id="D-1", geo="Dhaka", success=False),
    _ev("MFS_CASHOUT", 5, account_id="A-113", amount=20000, agent_id="G", geo="Dhaka", memo="cash"),
    _ev(
        "TRANSFER",
        6,
        account_id="A-113",
        amount=15000,
        rail="NPSB",
        device_id="D-1",
        geo="Dhaka",
        counterparty=_cp("X-9"),
        memo=None,
    ),
    _ev(
        "TRANSFER",
        7,
        customer=C2,
        account_id="A-2",
        amount=5,
        rail="NPSB",
        device_id="D-1",
        geo="Dhaka",
        counterparty=_cp("X-9", "2026-01-01"),
    ),
    _ev("CARD_TXN", 8, account_id="A-113", amount=100, card_id="K", merchant=MERCHANT, entry_mode="ONLINE"),
    _ev("CARD_TXN", 9, account_id="A-113", amount=900, card_id="K", merchant=MERCHANT, entry_mode="ONLINE"),
]
NOW_TRANSFER = _ev(
    "TRANSFER",
    10,
    account_id="A-113",
    amount=7000,
    rail="NPSB",
    device_id="D-1",
    geo="Ctg",
    counterparty=_cp("X-9"),
    memo="x",
)
NOW_CARD = _ev(
    "CARD_TXN", 10, account_id="A-113", amount=2000, card_id="K", merchant=MERCHANT, entry_mode="POS"
)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("f.dev_big_60m", 1),  # the 20000 cash-out has no device_id, so it never counts
        ("f.dev_people_60m", 2),
        ("f.devices_60m", 1),
        ("f.last_memo", None),  # the latest transfer's memo is null: missing, not the memo before it
        ("f.last_out_memo", None),
        ("f.last_reset_method", "CALL_CENTER"),
        ("f.new_device", "D-1"),
        ("f.mins_since_device_change", 9),
        ("f.mins_since_reset", 8),
        ("f.mins_since_login", 7),
        ("f.mins_since_fail", None),  # the failed login was another customer's
        ("f.out_new_sum_90m", 15000),  # only transfers whose first_seen is null
        ("f.senders_15m", 2),  # current event counts: A-113 and A-2
        ("f.cp_senders_30m", 2),
        ("f.senders_to_cp_60m", 2),
        ("f.payers_60m", 2),  # current event does not count, A-113 already sent at 23:06
        ("counterparty.mins_since_beneficiary_add", 10),
        ("txn.geo_is_home", False),
        ("f.agents_90m", 1),
        ("f.cash_max_45m", 20000),
        ("f.tr_max_60m", 15000),
    ],
)
def test_transfer_features(name, expected):
    got = Facts(NOW_TRANSFER, HISTORY, {"A-113": 1}, set()).get(name)
    assert got == expected and type(got) is type(expected)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("f.card_max_120m", 2000),  # current event also counts
        ("f.card_max_30m", 900),  # current event does not
        ("f.small_card_10m", 1),  # amount of at most 100: 100 counts, 900 doesn't
        ("f.card_cnt_5m", 2),
        ("f.card_txn_15m", 2),
        ("f.card_count_10m", 2),
        ("f.dev_big_60m", None),  # a card payment has no device_id: missing, not 0
        ("txn.geo_is_home", None),  # card payments carry no geo
        ("counterparty.is_new", None),  # transfers only
        ("f.cp_senders_30m", None),
    ],
)
def test_card_features(name, expected):
    assert Facts(NOW_CARD, HISTORY, {"A-113": 1}, set()).get(name) == expected


def test_whether_the_current_transfer_counts_differs_by_payee_feature():
    """senders_15m / cp_senders_30m / senders_to_cp_60m count the current event; payers_60m does not."""
    new_sender = NOW_TRANSFER | {"account_id": "A-NEW"}
    get = lambda name: Facts(new_sender, HISTORY, {}, set()).get(name)
    assert [get(n) for n in ("f.senders_15m", "f.cp_senders_30m", "f.senders_to_cp_60m", "f.payers_60m")] == [
        3,
        3,
        3,
        2,
    ]


def test_dev_big_counts_amount_of_at_least_10000():
    hist = [
        _ev(
            "TRANSFER",
            m,
            account_id="A-113",
            amount=a,
            rail="NPSB",
            device_id="D-1",
            geo="Dhaka",
            counterparty=_cp("X-1"),
        )
        for m, a in ((1, 10000), (2, 9999))
    ]
    assert Facts(NOW_TRANSFER, hist, {}, set()).get("f.dev_big_60m") == 1


def test_beneficiary_add_is_latest_same_customer_same_payee_full_minutes():
    add = lambda minute, cust=CUSTOMER, acct="X-9": {
        **_ev("BENEFICIARY_ADD", minute, cust),
        "beneficiary": {"account_id": acct, "bank": "b", "name": "n"},
    }
    now = NOW_TRANSFER | {"ts": "2026-12-10T23:30:59+06:00"}
    get = lambda hist: Facts(now, hist, {}, set()).get("counterparty.mins_since_beneficiary_add")
    assert get([add(0), add(20)]) == 10  # latest add, 10 min 59 s rounds down
    assert get([add(25, C2), add(26, acct="X-OTHER")]) is None  # another customer / another payee
    assert get([]) is None


def test_card_max_missing_when_nothing_qualifies():
    assert Facts(NOW_CARD, [], {}, set()).get("f.card_max_30m") is None
    assert Facts(NOW_CARD, [], {}, set()).get("f.card_max_120m") == 2000


# --- operators (RL §1.4) ---


def test_numbers_wider_than_32_bits():
    assert compare(2**40, "gt", 2**39) is True
    assert compare(2**40, "eq", 2**40) is True
    assert compare(2**40, "in", [2**40]) is True


# --- validation (PS §7, §8.4) ---


@pytest.mark.parametrize(
    "base,path,value,expected",
    [
        (EVENTS[6], "counterparty.first_seen", "2026-02-30", "INVALID_FIELD"),  # not a calendar date
        (EVENTS[6], "ts", "2026-12-10T23:20:00+00:00", "INVALID_FIELD"),  # always +06:00
        (EVENTS[6], "ts", "2026-12-10T23:20:00.5+06:00", "INVALID_FIELD"),  # whole seconds
        (EVENTS[6], "received_at", KeyError, "MISSING_FIELD"),
        (EVENTS[6], "seq", 0, "INVALID_FIELD"),
        (EVENTS[6], "session_id", None, "MISSING_FIELD"),
        (EVENTS[1], "config.accounts", {}, "INVALID_FIELD"),
        (EVENTS[1], "config.rules", KeyError, "MISSING_FIELD"),
        (EVENTS[1], "config.gap_timeout_ms", "1500", "INVALID_FIELD"),
        (EVENTS[5], "rules", "R-2", "INVALID_FIELD"),
        (EVENTS[2], "success", None, "MISSING_FIELD"),
    ],
)
def test_more_field_errors(base, path, value, expected):
    assert code(mutate(path, value, base)) == (400, expected)


def test_card_and_verdict_enums():
    card = {**NOW_CARD, "session_id": "S", "seq": 2, "received_at": NOW_CARD["ts"]}
    assert code(card | {"entry_mode": "ATM"}) == (400, "INVALID_FIELD")
    assert code(card | {"merchant": None}) == (400, "MISSING_FIELD")
    v = verdict(3, 2, "MAYBE") | {"session_id": "S", "received_at": "2026-12-10T23:30:00+06:00"}
    assert code(v) == (400, "INVALID_FIELD")


# --- sequencer (PS §6, §8.4) ---


def test_unknown_internal_payee_is_400_and_does_not_take_the_seq():
    async def go(c):
        await post(c, session("S-ia"))
        bad = of("S-ia", transfer(2, "23:00:00", 100, rail="INTERNAL", to="A-404"))
        return await post(c, bad), await post(c, of("S-ia", transfer(2, "23:00:00", 100)))

    bad, good = run(go)
    assert bad == (400, {"error": "UNKNOWN_ACCOUNT"})
    assert good[0] == 200 and good[1]["balance_after"] == 79900


def test_payload_mismatch_while_seq_is_still_waiting():
    async def go(c):
        await post(c, session("S-pm"))
        t3 = of("S-pm", transfer(3, "23:03:00", 100))
        waiting = asyncio.ensure_future(post(c, t3))
        await asyncio.sleep(0.05)
        mismatch = await post(c, {**t3, "amount": 101})
        await post(c, of("S-pm", transfer(2, "23:02:00", 100)))
        return mismatch, await waiting

    mismatch, first = run(go)
    assert mismatch == (409, {"error": "PAYLOAD_MISMATCH"})
    assert first[0] == 200 and first[1]["balance_after"] == 79800


def test_late_compile_that_finally_fails_keeps_previous_rules(monkeypatch):
    """RL §1.8: after a failed RULES_UPDATE the previous ruleset stays in force."""
    monkeypatch.setattr(sequencer, "DEADLINE_S", 0.5)
    monkeypatch.setattr(sequencer, "LATE_MARGIN_S", 0.1)
    doomed = {**HOLD_ALL, "rules": [{**HOLD_ALL["rules"][0], "text": "doomed text"}]}

    async def call(text):
        if text == "doomed text":
            await asyncio.sleep(0.7)
            raise RuntimeError("cannot compile")
        await asyncio.sleep(0.01)
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", call)

    async def go(c):
        await post(c, session("S-doom"))
        ack = await post(c, {**of("S-doom", EVENTS[5]), "seq": 2, "rules": doomed})
        await asyncio.sleep(2.0)  # both hedged calls (0.7 s each) have failed by now
        return ack, await post(c, of("S-doom", transfer(3, "23:20:00", 100)))

    ack, pay = run(go)
    assert ack[0] == 200
    assert pay[0] == 200 and pay[1]["decision"] == "APPROVE" and pay[1]["matched_rules"] == []


def test_dropped_seq_behind_late_rules_still_answers_in_time(monkeypatch):
    """PS §6.2 + §12: every /decide answered in time; scaled from 7.3 s / 0.4 s / 1.5 s."""
    monkeypatch.setattr(sequencer, "DEADLINE_S", 1.0)
    monkeypatch.setattr(sequencer, "LATE_MARGIN_S", 0.2)
    late = {**HOLD_ALL, "version": "late", "rules": [{**HOLD_ALL["rules"][0], "text": "late text"}]}
    BY_TEXT["late text"] = HOLD_ALL_COMPILED["H"]

    async def call(text):
        await asyncio.sleep(2.5 if text == "late text" else 0.01)
        return BY_TEXT[text]

    monkeypatch.setattr(compiler, "_call", call)

    async def go(c):
        await post(c, session("S-g", gap_ms=300))
        update = {**of("S-g", EVENTS[5]), "seq": 2, "rules": late}
        # seq 4 is dropped by the network
        return await asyncio.gather(
            post(c, update),
            post(c, of("S-g", transfer(3, "23:13:00", 100))),
            post(c, of("S-g", transfer(5, "23:15:00", 100))),
        )

    _, _, after_gap = run(go)
    assert after_gap[0] == 200
