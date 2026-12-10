import copy

from nightwatch.night import ACK, Night, build_ruleset
from tests.test_validation import EVENTS, NIGHT0

# R-2 of Night 0, compiled by hand exactly as RL §1.7 shows it.
NIGHT0_COMPILED = {
    "R-ATO-02": {
        "when": {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": True,
    },
    "R-ATO-03": {
        "when": {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        "stop": False,
    },
}


def start(config_overrides=None, ruleset_event=EVENTS[5], compiled=NIGHT0_COMPILED):
    config = copy.deepcopy(EVENTS[1]["config"])
    config.update(config_overrides or {})
    night = Night(config)
    night.process({**EVENTS[1], "config": config}, build_ruleset(ruleset_event["rules"], compiled))
    return night


def test_night0_end_to_end():
    night = Night(EVENTS[1]["config"])
    r1 = build_ruleset(EVENTS[1]["config"]["rules"], {"R-ATO-02": NIGHT0_COMPILED["R-ATO-02"]})
    r2 = build_ruleset(EVENTS[5]["rules"], NIGHT0_COMPILED)
    expected = {d["event"]["seq"]: (d["status"], d["body"]) for d in NIGHT0["deliveries"]}
    for seq in range(1, 8):
        ruleset = {1: r1, 5: r2}.get(seq)
        assert night.process(EVENTS[seq], ruleset) == expected[seq], seq


def transfer(seq, ts, amount, account="A-113", rail="NPSB", to="X-771"):
    t = copy.deepcopy(EVENTS[6])
    t.update(seq=seq, ts=f"2026-12-10T{ts}+06:00", amount=amount, account_id=account, rail=rail)
    t["counterparty"]["account_id"] = to
    return t


HOLD_ALL = {
    "version": "h",
    "default": {"decision": "APPROVE", "reason": "NONE"},
    "rules": [
        {"id": "H", "priority": 1, "enabled": True, "text": "..."},
        {"id": "Z", "priority": 2, "enabled": False, "text": "..."},
    ],
}
HOLD_ALL_COMPILED = {
    "H": {
        "when": {"fact": "event.amount", "op": "gte", "value": 1},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }
}


def test_hold_capacity_per_clock_hour_and_verdicts():
    night = start({"hold_capacity_per_hour": 1}, {"rules": HOLD_ALL}, HOLD_ALL_COMPILED)
    s, b = night.process(transfer(2, "23:10:00", 1000))
    assert (b["decision"], b["balance_after"]) == ("HOLD", 79000)
    s, b = night.process(transfer(3, "23:59:59", 1000))
    assert (b["decision"], b["reason_codes"], b["matched_rules"]) == (
        "APPROVE",
        ["HOLD_CAPACITY_EXCEEDED"],
        ["H"],
    )
    assert b["balance_after"] == 78000 and b["facts"] == {}
    # capacity never comes back within the hour, even after a verdict
    night.process(
        {
            "seq": 4,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T23:59:59+06:00",
            "ref_seq": 2,
            "verdict": "FRAUD",
        }
    )
    assert night.available["A-113"] == 79000  # released
    assert night.fraud_payees == {"X-771"}
    s, b = night.process(transfer(5, "23:59:59", 1000))
    assert b["decision"] == "APPROVE"
    # next clock hour (crossing midnight) has fresh capacity
    s, b = night.process(transfer(6, "00:00:00", 1000) | {"ts": "2026-12-11T00:00:00+06:00"})
    assert b["decision"] == "HOLD"
    # a repeated verdict changes nothing
    night.process(
        {
            "seq": 7,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-11T00:01:00+06:00",
            "ref_seq": 2,
            "verdict": "FRAUD",
        }
    )
    assert night.available["A-113"] == 77000


def test_funds_frozen_and_money_in():
    night = start()
    s, b = night.process(transfer(2, "23:00:00", 80001))
    assert (b["decision"], b["reason_codes"], b["balance_after"]) == (
        "DECLINE",
        ["INSUFFICIENT_FUNDS"],
        80000,
    )
    assert "facts" not in b
    s, b = night.process(transfer(3, "23:00:01", 80000))  # equal to available balance passes
    assert b["decision"] == "APPROVE" and b["balance_after"] == 0
    night.frozen.add("A-113")
    credit = {
        "seq": 4,
        "type": "SALARY_CREDIT",
        "ts": "2026-12-10T23:01:00+06:00",
        "account_id": "A-113",
        "amount": 500,
        "customer": EVENTS[6]["customer"],
        "source": "ACME",
    }
    s, b = night.process(credit)
    assert (b["decision"], b["balance_after"]) == ("APPROVE", 500)
    s, b = night.process(transfer(5, "23:02:00", 1))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"]


def test_freeze_and_internal_legit_capture():
    accounts = [
        {"account_id": "A-113", "customer_id": "C-113", "balance": 80000},
        {"account_id": "A-200", "customer_id": "C-200", "balance": 0},
    ]
    night = start({"accounts": accounts, "hold_capacity_per_hour": 5}, {"rules": HOLD_ALL}, HOLD_ALL_COMPILED)
    night.process(transfer(2, "23:00:00", 300, rail="INTERNAL", to="A-200"))
    assert night.available["A-200"] == 0  # held internal transfers credit only on LEGIT
    night.process(
        {
            "seq": 3,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T23:05:00+06:00",
            "ref_seq": 2,
            "verdict": "LEGIT",
        }
    )
    assert night.available == {"A-113": 79700, "A-200": 300}
    assert night.fraud_payees == set()


def test_compile_failure_keeps_previous_rules():
    night = start()
    status, body = night.process(EVENTS[5], None)
    assert (status, body) == (422, {"error": "COMPILATION_FAILED"})
    assert night.ruleset["rules"]


def test_failed_session_start_uses_default():
    night = Night(EVENTS[1]["config"])
    assert night.process(EVENTS[1], None)[0] == 422
    s, b = night.process(transfer(2, "23:00:00", 100))
    assert (b["decision"], b["matched_rules"], b["facts"]) == ("APPROVE", [], {})


def test_non_money_events_ack():
    night = start()
    assert night.process(EVENTS[2]) == (200, ACK)
