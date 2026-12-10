"""Fact lookup: event fields, built-in facts (RL §2.3) and features (RL §2.4).

Every lookup returns None for missing. Anything not in the keyword table is missing (RL §1.6).
"""

import json
from datetime import date, datetime

OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


def path(obj, dotted):
    """Value at a dotted path, or None if absent anywhere along it."""
    for part in dotted.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _ts(event):
    return datetime.fromisoformat(event["ts"])


def _minutes(later, earlier):
    return int((_ts(later) - _ts(earlier)).total_seconds() // 60)


# keyword: (event types, key path, window minutes or None, aggregate, current counts?, filter)
# aggregate: "count" | ("sum"|"max", field) | ("distinct", field) | ("latest", field) | "since"
def _f(types, key, window, agg, cur=False, where=None):
    return {"types": types, "key": key, "window": window, "agg": agg, "cur": cur, "where": where}


_failed = lambda e: e.get("success") is False
_succeeded = lambda e: e.get("success") is True
_amount = ("sum", "amount")

FEATURES = {
    "f.agents_90m": _f(("MFS_CASHOUT",), "account_id", 90, ("distinct", "agent_id"), cur=True),
    "f.bills_20m": _f(("BILL_PAY",), "account_id", 20, "count"),
    "f.card_30m": _f(("CARD_TXN",), "card_id", 30, "count"),
    "f.card_cnt_5m": _f(("CARD_TXN",), "card_id", 5, "count"),
    "f.card_count_10m": _f(("CARD_TXN",), "card_id", 10, "count"),
    "f.card_max_120m": _f(("CARD_TXN",), "card_id", 120, ("max", "amount"), cur=True),
    "f.card_max_30m": _f(("CARD_TXN",), "card_id", 30, ("max", "amount")),
    "f.card_txn_15m": _f(("CARD_TXN",), "card_id", 15, "count"),
    "f.cash_count_60m": _f(("MFS_CASHOUT",), "customer.id", 60, "count"),
    "f.cash_max_45m": _f(("MFS_CASHOUT",), "account_id", 45, ("max", "amount")),
    "f.cashouts_10m": _f(("MFS_CASHOUT",), "account_id", 10, "count"),
    "f.cp_senders_30m": _f(
        ("TRANSFER",), "counterparty.account_id", 30, ("distinct", "account_id"), cur=True
    ),
    "f.cust_amt_60m": _f(("TRANSFER", "LOGIN"), "customer.id", 60, _amount),
    "f.dev_big_60m": _f(
        ("TRANSFER", "MFS_CASHOUT"),
        "device_id",
        60,
        "count",
        where=lambda e: isinstance(e.get("amount"), int) and e["amount"] >= 10000,
    ),
    "f.dev_fail_30m": _f(("LOGIN",), "device_id", 30, "count", where=_failed),
    "f.dev_people_60m": _f(("LOGIN", "TRANSFER"), "device_id", 60, ("distinct", "customer.id")),
    "f.devices_60m": _f(("LOGIN",), "customer.id", 60, ("distinct", "device_id")),
    "f.failed_25m": _f(("LOGIN",), "customer.id", 25, "count", where=_failed),
    "f.last_memo": _f(("TRANSFER",), "account_id", None, ("latest", "memo")),
    "f.last_out_memo": _f(("TRANSFER", "MFS_CASHOUT"), "account_id", None, ("latest", "memo")),
    "f.last_reset_method": _f(("PASSWORD_RESET",), "customer.id", None, ("latest", "method")),
    "f.mins_since_device_change": _f(("DEVICE_CHANGE",), "customer.id", None, "since"),
    "f.mins_since_fail": _f(("LOGIN",), "customer.id", None, "since", where=_failed),
    "f.mins_since_login": _f(("LOGIN",), "customer.id", None, "since", where=_succeeded),
    "f.mins_since_out": _f(OUT, "account_id", None, "since"),
    "f.mins_since_reset": _f(("PASSWORD_RESET",), "customer.id", None, "since"),
    "f.mins_since_sim_swap": _f(("SIM_SWAP",), "customer.id", None, "since"),
    "f.new_device": _f(("DEVICE_CHANGE",), "customer.id", None, ("latest", "new_device_id")),
    "f.out_cnt_60m": _f(OUT, "account_id", 60, "count"),
    "f.out_new_sum_90m": _f(
        ("TRANSFER",), "account_id", 90, _amount, where=lambda e: path(e, "counterparty.first_seen") is None
    ),
    "f.out_sum_30m_inc": _f(OUT, "account_id", 30, _amount, cur=True),
    "f.payers_60m": _f(("TRANSFER",), "counterparty.account_id", 60, ("distinct", "account_id")),
    "f.senders_15m": _f(("TRANSFER",), "counterparty.account_id", 15, ("distinct", "account_id"), cur=True),
    "f.senders_to_cp_60m": _f(
        ("TRANSFER",), "counterparty.account_id", 60, ("distinct", "account_id"), cur=True
    ),
    "f.small_card_10m": _f(
        ("CARD_TXN",),
        "card_id",
        10,
        "count",
        where=lambda e: isinstance(e.get("amount"), int) and e["amount"] <= 100,
    ),
    "f.tr_max_60m": _f(("TRANSFER",), "account_id", 60, ("max", "amount")),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _f(("LOGIN",), "customer.id", _n, "count", where=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _f(OUT, "account_id", _n, "count")
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _f(OUT, "account_id", _n, _amount)


def feature(spec, event, history):
    """Compute one feature for `event` over `history` (earlier processed events, seq order)."""
    key = path(event, spec["key"])
    if key is None:
        return None
    now = _ts(event)
    pool = list(history) + ([event] if spec["cur"] else [])
    rows = [
        e
        for e in pool
        if e["type"] in spec["types"]
        and _same_key(path(e, spec["key"]), key)
        and (spec["window"] is None or (now - _ts(e)).total_seconds() <= spec["window"] * 60)
        and (spec["where"] is None or spec["where"](e))
    ]
    agg = spec["agg"]
    if agg == "count":
        return len(rows)
    if agg == "since":
        return _minutes(event, rows[-1]) if rows else None
    kind, field = agg
    if kind == "latest":
        return path(rows[-1], field) if rows else None
    values = [path(e, field) for e in rows]
    values = [v for v in values if v is not None]
    if kind == "sum":
        return sum(v for v in values if isinstance(v, int) and not isinstance(v, bool))
    if kind == "max":
        nums = [v for v in values if isinstance(v, int) and not isinstance(v, bool)]
        return max(nums) if nums else None
    if kind == "distinct":  # values of different types differ: "1" != 1
        return len({json.dumps(v, sort_keys=True) for v in values})
    raise ValueError(agg)


def _same_key(a, b):
    return a is not None and type(a) is type(b) and a == b


class Facts:
    """Fact values for one event at rule-engine time (pipeline step 4)."""

    def __init__(self, event, history, available, fraud_payees):
        self.event, self.history = event, history
        self.available, self.fraud_payees = available, fraud_payees
        self.cache = {}

    def get(self, name):
        if name not in self.cache:
            self.cache[name] = self._compute(name)
        return self.cache[name]

    def _compute(self, name):
        ev = self.event
        if name.startswith("event."):
            return path(ev, name[len("event.") :])
        if name in FEATURES:
            return feature(FEATURES[name], ev, self.history)
        money_out = ev["type"] in OUT
        transfer = ev["type"] == "TRANSFER"
        if name == "account.balance":
            return self.available.get(ev["account_id"]) if money_out else None
        if name == "txn.hour":
            return _ts(ev).hour if money_out else None
        if name == "txn.geo_is_home":
            return (
                ev["geo"] == ev["customer"]["home_geo"] if ev["type"] in ("TRANSFER", "MFS_CASHOUT") else None
            )
        if name == "txn.amount_pct_of_monthly_avg":
            return ev["amount"] * 100 // max(1, ev["customer"]["avg_monthly_out"]) if money_out else None
        if not transfer:
            return None
        cp = ev["counterparty"]
        if name == "counterparty.is_new":
            return cp["first_seen"] is None
        if name == "counterparty.first_seen_days":
            if cp["first_seen"] is None:
                return None
            return (_ts(ev).date() - date.fromisoformat(cp["first_seen"])).days
        if name == "counterparty.confirmed_fraud":
            return cp["account_id"] in self.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            adds = [
                e
                for e in self.history
                if e["type"] == "BENEFICIARY_ADD"
                and e["customer"]["id"] == ev["customer"]["id"]
                and e["beneficiary"]["account_id"] == cp["account_id"]
            ]
            return _minutes(ev, adds[-1]) if adds else None
        return None
