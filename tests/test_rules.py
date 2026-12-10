import copy

from nightwatch.facts import Facts
from nightwatch.rules import compare, evaluate, facts_read, run_rules
from tests.test_validation import EVENTS

TRANSFER = EVENTS[6]


def ev(etype, ts, **fields):
    base = {"type": etype, "ts": f"2026-12-10T{ts}+06:00", "customer": TRANSFER["customer"]}
    base.update(fields)
    return base


def facts(event, history, available=None, fraud=()):
    return Facts(event, history, available or {"A-113": 80000}, set(fraud))


# --- operators (RL §1.4) ---


def test_missing_is_false_for_every_op_but_is_missing():
    for op, value in [("eq", 1), ("neq", 1), ("gt", 0), ("in", [1]), ("not_in", [1]), ("contains_any", [""])]:
        assert compare(None, op, value) is False
    assert compare(None, "is_missing", None) is True
    assert evaluate({"not": {"fact": "x", "op": "neq", "value": 1}}, lambda n: None) is True


def test_strict_types():
    assert compare(True, "eq", 1) is False
    assert compare(1, "eq", True) is False
    assert compare(True, "neq", 1) is False  # type mismatch is false, not "not equal"
    assert compare(True, "gt", 0) is False
    assert compare(1, "in", [True, "1"]) is False
    assert compare(1, "not_in", [True, "1"]) is True
    assert compare(2**40, "gte", 2**40) is True


def test_lists_and_contains_any():
    assert compare("x", "in", []) is False
    assert compare("x", "not_in", []) is True
    assert compare("Café Bonus", "contains_any", ["CAFÉ"]) is True  # NFC + lower on both sides
    assert compare("abc", "contains_any", []) is False
    assert compare("abc", "contains_any", [""]) is True
    assert compare(5, "contains_any", ["5"]) is False


def test_empty_groups():
    assert evaluate({"all": []}, lambda n: None) is True
    assert evaluate({"any": []}, lambda n: None) is False


def rule(rid, decision, reason, when, stop=False, freeze=False):
    return {
        "id": rid,
        "when": when,
        "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop,
    }


TRUE = {"all": []}
DEFAULT = {"decision": "APPROVE", "reason": "NONE"}


def test_combination():
    assert run_rules([], DEFAULT, None)[:2] == ("APPROVE", ["NONE"])
    rules = [
        rule("a", "HOLD", "MULE_ACTIVITY", TRUE),
        rule("b", "APPROVE", "NONE", TRUE),
        rule("c", "DECLINE", "MULE_ACTIVITY", TRUE),
        rule("d", "HOLD", "CARD_TESTING", TRUE, stop=True),
        rule("e", "DECLINE", "ACCOUNT_TAKEOVER", TRUE),
    ]
    decision, reasons, matched = run_rules(rules, DEFAULT, lambda n: None)
    assert decision == "DECLINE"
    assert reasons == ["MULE_ACTIVITY"]  # only from rules with the winning decision (c), not a or d
    assert [r["id"] for r in matched] == ["a", "b", "c", "d"]
    # HOLD wins: reasons of the HOLD rules in evaluation order; the APPROVE rule's NONE is not one of them
    decision, reasons, _ = run_rules([rules[1], rules[3], rules[0]], DEFAULT, lambda n: None)
    assert (decision, reasons) == ("HOLD", ["CARD_TESTING"])
    hold_rules = [rule("x", "HOLD", "CARD_TESTING", TRUE), rule("y", "APPROVE", "NONE", TRUE)]
    hold_rules.append(rule("z", "HOLD", "MULE_ACTIVITY", TRUE))
    assert run_rules(hold_rules, DEFAULT, lambda n: None)[:2] == ("HOLD", ["CARD_TESTING", "MULE_ACTIVITY"])


# --- facts and features (RL §2) ---

NIGHT0_HISTORY = [EVENTS[s] for s in (1, 2, 3, 4, 5)]


def test_night0_facts():
    f = facts(TRANSFER, NIGHT0_HISTORY)
    assert {
        n: f.get(n)
        for n in ("f.mins_since_sim_swap", "counterparty.is_new", "f.out_count_10m", "f.failed_logins_45m")
    } == {
        "f.mins_since_sim_swap": 15,
        "counterparty.is_new": True,
        "f.out_count_10m": 0,
        "f.failed_logins_45m": 2,
    }


def test_undefined_names_are_missing():
    f = facts(TRANSFER, NIGHT0_HISTORY)
    for name in (
        "f.out_count_45m",
        "f.failed_logins_25m",
        "account.risk_score",
        "f.card_30m",
        "counterparty.first_seen_days",
        "event.merchant.category",
        "event.memo.x",
    ):
        assert f.get(name) is None, name


def test_builtins():
    f = facts(TRANSFER, NIGHT0_HISTORY, available={"A-113": 65000})
    assert f.get("account.balance") == 65000
    assert f.get("txn.hour") == 23
    assert f.get("txn.geo_is_home") is False
    assert f.get("txn.amount_pct_of_monthly_avg") == 50
    assert f.get("counterparty.confirmed_fraud") is False
    assert facts(TRANSFER, [], fraud={"X-771"}).get("counterparty.confirmed_fraud") is True
    t = copy.deepcopy(TRANSFER)
    t["counterparty"]["first_seen"] = "2026-12-09"
    assert facts(t, []).get("counterparty.first_seen_days") == 1
    card = ev("CARD_TXN", "23:00:00", account_id="A-113", amount=50, card_id="K1")
    assert facts(card, []).get("txn.geo_is_home") is None
    assert facts(card, []).get("counterparty.is_new") is None


def test_window_is_inclusive_and_current_rule():
    out = lambda ts, amt: ev(
        "TRANSFER",
        ts,
        account_id="A-113",
        amount=amt,
        device_id="D1",
        counterparty={"account_id": "X-1", "first_seen": None},
    )
    history = [out("22:49:59", 100), out("22:50:00", 200), out("23:10:00", 300)]
    cur = out("23:20:00", 400)
    f = facts(cur, history)
    assert f.get("f.out_count_30m") == 2  # 22:50:00 (exactly 30 min) in, 22:49:59 out
    assert f.get("f.out_sum_30m") == 500
    assert f.get("f.out_sum_30m_inc") == 900  # current counts
    assert f.get("f.senders_to_cp_60m") == 1 and f.get("f.payers_60m") == 1
    assert facts(cur, []).get("f.payers_60m") == 0
    assert facts(cur, []).get("f.senders_to_cp_60m") == 1
    assert facts(cur, []).get("f.tr_max_60m") is None
    assert f.get("f.mins_since_out") == 10


def test_missing_key_gives_missing_not_zero():
    cash = ev("MFS_CASHOUT", "23:00:00", account_id="A-113", amount=500, agent_id="G1", geo="Dhaka")
    assert facts(cash, []).get("f.dev_fail_30m") is None  # cash-outs have no device_id
    assert facts(cash, []).get("f.cashouts_10m") == 0
    assert facts(cash, []).get("f.agents_90m") == 1


def test_cust_amt_skips_logins_and_cash_count_keys_on_customer():
    login = ev("LOGIN", "23:00:00", device_id="D1", geo="Dhaka", success=True)
    tr = ev(
        "TRANSFER",
        "23:05:00",
        account_id="A-113",
        amount=700,
        device_id="D1",
        counterparty={"account_id": "X-1", "first_seen": None},
    )
    cur = ev(
        "TRANSFER",
        "23:10:00",
        account_id="A-113",
        amount=1,
        device_id="D1",
        counterparty={"account_id": "X-1", "first_seen": None},
    )
    assert facts(cur, [login, tr]).get("f.cust_amt_60m") == 700
    other_acct = ev("MFS_CASHOUT", "23:00:00", account_id="A-999", amount=5, agent_id="G", geo="X")
    cash = ev("MFS_CASHOUT", "23:01:00", account_id="A-113", amount=5, agent_id="G", geo="X")
    assert facts(cash, [other_acct]).get("f.cash_count_60m") == 1
    assert facts(cash, [other_acct]).get("f.cashouts_10m") == 0


def test_facts_read_order():
    when = {
        "all": [
            {"fact": "a", "op": "eq", "value": 1},
            {"any": [{"fact": "b", "op": "eq", "value": 1}, {"not": {"fact": "a", "op": "eq", "value": 2}}]},
        ]
    }
    assert facts_read(when) == ["a", "b"]
