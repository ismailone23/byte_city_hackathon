import asyncio
import json

import pytest

from nightwatch import compiler
from tests.test_night import NIGHT0_COMPILED


def test_to_rule_forces_freeze_only_on_decline():
    out = {"when": {"all": []}, "decision": "HOLD", "reason": "NONE", "freeze": True, "stop": False}
    assert compiler.to_rule(out)["then"]["freeze"] is False


def test_to_rule_rejects_bad_leaf():
    with pytest.raises(ValueError):
        compiler.to_rule(
            {
                "when": {"fact": "x", "op": "approx"},
                "decision": "HOLD",
                "reason": "NONE",
                "freeze": False,
                "stop": False,
            }
        )


def test_start_ruleset_compiles_enabled_rules_once(monkeypatch):
    calls = []

    async def fake(text):
        calls.append(text)
        return NIGHT0_COMPILED["R-ATO-03"]

    monkeypatch.setattr(compiler, "_call", fake)
    monkeypatch.setattr(compiler, "_cache", {})
    rules = {
        "rules": [
            {"id": "A", "enabled": True, "text": "t1"},
            {"id": "B", "enabled": False, "text": "t2"},
            {"id": "C", "enabled": True, "text": "t1"},
        ]
    }

    async def run():
        first = await compiler.start_ruleset(rules)
        again = await compiler.start_ruleset(rules)
        return first, again

    first, again = asyncio.run(run())
    assert set(first) == {"A", "C"} and first == again
    assert calls == ["t1"]


def _hedge_run(monkeypatch, behaviours):
    """behaviours: per call, (delay seconds, result or exception)."""
    monkeypatch.setattr(compiler, "HEDGE_S", 0.1)
    monkeypatch.setattr(compiler, "COMPILE_BUDGET_S", 1.0)
    calls = []

    async def fake(text):
        delay, out = behaviours[len(calls)]
        calls.append(text)
        await asyncio.sleep(delay)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(compiler, "_call", fake)

    async def go():
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        try:
            return await compiler._compile_text("t"), loop.time() - t0, len(calls)
        except Exception as e:
            return e, loop.time() - t0, len(calls)

    return asyncio.run(go())


def test_hedge_beats_a_slow_first_call(monkeypatch):
    got, took, n = _hedge_run(monkeypatch, [(5, "slow"), (0.01, "fast")])
    assert (got, n) == ("fast", 2) and took < 0.3


def test_fast_failure_hedges_immediately(monkeypatch):
    got, took, n = _hedge_run(monkeypatch, [(0.01, ValueError("bad")), (0.01, "ok")])
    assert (got, n) == ("ok", 2) and took < 0.1


def test_first_call_wins_without_hedge(monkeypatch):
    got, took, n = _hedge_run(monkeypatch, [(0.01, "first"), (0.01, "unused")])
    assert (got, n) == ("first", 1)


def test_gives_up_within_budget(monkeypatch):
    got, took, n = _hedge_run(monkeypatch, [(5, "x"), (5, "y"), (5, "z")])
    assert isinstance(got, TimeoutError) and took < 1.2


def test_suspect_catches_near_duplicate_features():
    inc = "the total amount ... in the 30 minutes before this event, including this one, is more than 1"
    exc = "the total amount ... in the 30 minutes before this event is more than 1"
    leaf = lambda f: {"fact": f, "op": "gt", "value": 1}
    assert compiler.suspect(inc, leaf("f.out_sum_30m"))
    assert compiler.suspect(inc, leaf("f.out_sum_30m_inc")) is None
    assert compiler.suspect(exc, leaf("f.out_sum_30m_inc"))
    assert (
        compiler.suspect("the count of payments in the 30 minutes before this one", leaf("f.out_sum_30m"))
        is None
    )
    assert compiler.suspect("more than 3 card payments in the 10 minutes before", leaf("f.card_cnt_5m"))
    assert compiler.suspect("3 or more times in the 50 minutes before", leaf("f.failed_logins_50m")) is None


def test_suspect_never_rejects_a_correct_rule_with_several_features():
    # "including this one" belongs to the first clause only; f.payers_60m (current not counted) is right.
    text = (
        "Hold it for the analysts as mule activity when both the total amount of outgoing payments (transfers, "
        "MFS cash-outs, card payments or bill payments) this account made in the 30 minutes before this event, "
        "including this one, is more than 100000 Taka, and the number of different accounts that sent transfers "
        "to this payee in the 60 minutes before this one is 3 or more. Keep checking the rest."
    )
    when = {
        "all": [
            {"fact": "f.out_sum_30m_inc", "op": "gt", "value": 100000},
            {"fact": "f.payers_60m", "op": "gte", "value": 3},
        ]
    }
    assert compiler.suspect(text, when) is None
    # the window check still applies to every feature of the rule
    assert compiler.suspect(text.replace("60 minutes", "45 minutes"), when)


def test_all_suspect_falls_back_to_first_translation(monkeypatch):
    first = compiler.Suspect({"rule": 1}, "why")
    got, took, n = _hedge_run(
        monkeypatch, [(0.01, first), (0.01, compiler.Suspect({"rule": 2}, "why")), (0.01, ValueError())]
    )
    assert (got, n) == ({"rule": 1}, 3)


def test_suspect_first_then_clean_wins(monkeypatch):
    got, took, n = _hedge_run(
        monkeypatch, [(0.01, compiler.Suspect({"rule": 1}, "why")), (0.01, {"rule": 2})]
    )
    assert (got, n) == ({"rule": 2}, 2)


def test_retry_after_parses_openai_hint():
    assert compiler._retry_after("Please try again in 53ms.") == pytest.approx(0.103)
    assert compiler._retry_after("Please try again in 1.2s.") == pytest.approx(1.25)
    assert compiler._retry_after("Please try again in 30s.") == 2.0
    assert compiler._retry_after("no hint") == 0.5


def test_canonical_fact_names():
    for variant, name in [
        ("f.out_count_60m", "f.out_cnt_60m"),
        ("f.out_cnt_10m", "f.out_count_10m"),
        ("f.failed_logins_25m", "f.failed_25m"),
        ("f.failed_45m", "f.failed_logins_45m"),
        ("f.card_count_5m", "f.card_cnt_5m"),
        ("f.card_cnt_15m", "f.card_txn_15m"),
        ("f.card_count_30m", "f.card_30m"),
    ]:
        assert compiler.canonical_fact(variant) == name
    for undefined in ("f.failed_logins_50m", "f.out_count_45m", "f.card_max_30m", "f.card_max_120m"):
        assert compiler.canonical_fact(undefined) == undefined


def test_canonical_enum_values():
    cv = compiler.canonical_value
    assert cv("event.customer.segment", ["student", "Salaried"], "in") == ["STUDENT", "SALARIED"]
    assert cv("event.customer.segment", "expat family") == "EXPAT_FAMILY"
    assert cv("event.customer.age_band", "60+") == "60+"
    assert cv("event.rail", ["internal"], "not_in") == ["INTERNAL"]
    assert cv("event.type", ["card payment", "MFS cash-out"], "in") == ["CARD_TXN", "MFS_CASHOUT"]
    assert cv("event.memo", ["lottery"], "contains_any") == ["lottery"]  # open text is never touched
    assert cv("event.customer.segment", "VIP") == "VIP"  # not an enum value: left as written
    assert cv("event.customer.segment", 1) == 1
    # punctuation changes meaning: "N-P-S-B" is not the rail NPSB, for exact or substring operators
    assert cv("event.rail", "N-P-S-B", "eq") == "N-P-S-B"
    assert cv("event.rail", ["N-P-S-B", "npsb"], "contains_any") == ["N-P-S-B", "npsb"]
    # a value the rule text quotes is kept exactly, even in the wrong case
    assert cv("event.customer.segment", "student", "eq", 'segment is exactly "student"') == "student"
    assert cv("event.customer.segment", "student", "eq", "segment is student") == "STUDENT"


def test_quoted_substring_survives_compilation():
    out = {"when": {"fact": "event.rail", "op": "contains_any", "value": ["N-P-S-B"]}}
    out |= {"decision": "HOLD", "reason": "NONE", "freeze": False, "stop": False}
    rule = compiler.to_rule(out, 'If the rail contains "N-P-S-B", hold it.')
    assert rule["when"]["value"] == ["N-P-S-B"]


def test_suspect_judges_current_event_wording_per_clause():
    text = (
        "Hold it for the analysts as mule activity when both the total amount of outgoing payments (transfers, "
        "MFS cash-outs, card payments or bill payments) this account made in the 30 minutes before this event, "
        "including this one, is more than 100000 Taka, and the number of different accounts that sent transfers "
        "to this payee in the 60 minutes before this one is 3 or more. Keep checking the rest."
    )
    both = lambda a, b: {"all": [{"fact": a, "op": "gt", "value": 1}, {"fact": b, "op": "gte", "value": 3}]}
    assert compiler.suspect(text, both("f.out_sum_30m_inc", "f.payers_60m")) is None
    # counting the current payer where the rule excludes it (can turn a HOLD into an APPROVE)
    assert compiler.suspect(text, both("f.out_sum_30m_inc", "f.senders_to_cp_60m"))
    assert compiler.suspect(text, both("f.out_sum_30m", "f.payers_60m"))
    excluded = "3 or more different accounts sent transfers to this payee in the 60 minutes before this event, not counting this transfer"
    assert compiler.suspect(excluded, {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 3})
    assert compiler.suspect(excluded, {"fact": "f.payers_60m", "op": "gte", "value": 3}) is None


def test_transient_errors_are_retried_bounded_and_quota_is_not(monkeypatch):
    import httpx
    from openai import InternalServerError, RateLimitError

    req = httpx.Request("POST", "https://api.openai.com/v1/responses")

    def err(cls, status, msg):
        return cls(msg, response=httpx.Response(status, request=req), body=None)

    calls = []

    class Fake:
        class responses:
            @staticmethod
            async def create(**_):
                calls.append(1)
                e = errs.pop(0)
                if isinstance(e, Exception):
                    raise e
                return e

    monkeypatch.setattr(compiler, "_openai", lambda: Fake)
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())

    errs = [err(RateLimitError, 429, "Please try again in 1ms.") for _ in range(20)]
    with pytest.raises(RateLimitError):
        asyncio.run(compiler._call("t"))
    assert len(calls) == compiler.RETRIES

    calls.clear()
    errs = [err(RateLimitError, 429, "Your organization has reached its configured enforced spend limit.")]
    with pytest.raises(RateLimitError):
        asyncio.run(compiler._call("t"))
    assert len(calls) == 1

    # an overloaded backend (503) is waited out, then the compile succeeds
    calls.clear()
    out = {"when": {"fact": "event.amount", "op": "gt", "value": 1}, "decision": "HOLD", "reason": "NONE"}
    ok = type("R", (), {"output_text": json.dumps({**out, "freeze": False, "stop": False})})()
    errs = [err(InternalServerError, 503, "gateway route class is temporarily overloaded")] * 3 + [ok]
    assert asyncio.run(compiler._call("amount more than 1"))["then"]["decision"] == "HOLD"
    assert len(calls) == 4


async def _noop():
    return None


def test_suspect_catches_a_dropped_percent_of_monthly_average_clause():
    text = (
        "If the account has been inactive for 180 days or more before tonight and the amount is at least 300 "
        "percent of the customer's average monthly outgoing payments, decline it as a dormant reactivation."
    )
    days = {"fact": "event.customer.last_active_days", "op": "gte", "value": 180}
    pct = {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 300}
    assert compiler.suspect(text, {"all": [days, pct]}) is None
    assert compiler.suspect(text, days)
