"""Stateless request validation (PS §8.4). Session/account checks need state and live in night.py."""

import json
import re
from datetime import datetime


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}

_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _ok_ts(v):
    if not (isinstance(v, str) and _TS.fullmatch(v)):
        return False
    try:
        datetime.fromisoformat(v)
        return True
    except ValueError:
        return False


def _ok_date(v):
    if not (isinstance(v, str) and _DATE.fullmatch(v)):
        return False
    try:
        datetime.strptime(v, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _int(v, minimum=None):
    return type(v) is int and (minimum is None or v >= minimum)  # bool is not int here


# Leaf checkers: value -> bool. Nested blocks are dicts of checkers.
STR = lambda v: isinstance(v, str)
BOOL = lambda v: type(v) is bool
TS = _ok_ts
AMOUNT = lambda v: _int(v, 1)
NONNEG = lambda v: _int(v, 0)
SEQ = lambda v: _int(v, 1)
enum = lambda *vals: lambda v: isinstance(v, str) and v in vals

CUSTOMER = {
    "id": STR,
    "segment": enum("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
    "age_band": enum("18-25", "26-35", "36-45", "46-59", "60+"),
    "account_age_days": NONNEG,
    "last_active_days": NONNEG,
    "avg_monthly_out": NONNEG,
    "home_geo": STR,
}
PARTY = {"account_id": STR, "bank": STR, "name": STR}
COUNTERPARTY = {**PARTY, "first_seen": "nullable_date"}
MERCHANT = {"id": STR, "category": STR, "country": STR}
ACCOUNT_ROW = {"account_id": STR, "customer_id": STR, "balance": lambda v: _int(v)}
CONFIG = {
    "night_start": TS,
    "night_end": TS,
    "hold_capacity_per_hour": NONNEG,
    "gap_timeout_ms": NONNEG,
    "accounts": [ACCOUNT_ROW],
    "rules": "object",  # rulesets are always well-formed (RL §1.1): never validate them
}

TYPES = {
    "ANALYST_VERDICT": {"ref_seq": SEQ, "verdict": enum("FRAUD", "LEGIT")},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": PARTY},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": STR, "amount": AMOUNT, "biller_category": STR},
    "CARD_TXN": {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "card_id": STR,
        "merchant": MERCHANT,
        "entry_mode": enum("ONLINE", "POS"),
    },
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": STR, "new_device_id": STR},
    "LOGIN": {"customer": CUSTOMER, "device_id": STR, "geo": STR, "success": BOOL},
    "MFS_CASHOUT": {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "agent_id": STR,
        "geo": STR,
        "memo": "optional_str",
    },
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": STR, "method": STR},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": STR, "amount": AMOUNT, "source_country": STR},
    "RULES_UPDATE": {"rules": "object"},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": STR, "amount": AMOUNT, "source": STR},
    "SESSION_END": {},
    "SESSION_START": {"config": CONFIG},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "rail": enum("NPSB", "BEFTN", "RTGS", "INTERNAL"),
        "device_id": STR,
        "geo": STR,
        "counterparty": COUNTERPARTY,
        "memo": "optional_str",
    },
}
ENVELOPE = {"session_id": STR, "seq": SEQ, "ts": TS, "received_at": TS}

_MISSING = ApiError(400, "MISSING_FIELD")
_INVALID = ApiError(400, "INVALID_FIELD")


def _check(obj: dict, spec: dict):
    """Raise MISSING_FIELD / INVALID_FIELD for the first problem in obj against spec."""
    for key, rule in spec.items():
        present = key in obj
        val = obj.get(key)
        if rule == "optional_str":
            if val is not None and not isinstance(val, str):
                raise _INVALID
        elif rule == "nullable_date":  # key required, value may be null
            if not present:
                raise _MISSING
            if val is not None and not _ok_date(val):
                raise _INVALID
        elif val is None:
            raise _MISSING
        elif rule == "object":
            if not isinstance(val, dict):
                raise _INVALID
        elif isinstance(rule, dict):
            if not isinstance(val, dict):
                raise _INVALID
            _check(val, rule)
        elif isinstance(rule, list):
            if not isinstance(val, list):
                raise _INVALID
            for item in val:
                if not isinstance(item, dict):
                    raise _INVALID
                _check(item, rule[0])
        elif not rule(val):
            raise _INVALID


def parse_event(raw: bytes) -> dict:
    """Parse and validate one /decide body. Raises ApiError(400, ...)."""
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "MALFORMED_JSON")
    if not isinstance(event, dict):
        raise ApiError(400, "MALFORMED_JSON")
    etype = event.get("type")
    if etype is None:
        raise _MISSING
    if not isinstance(etype, str) or etype not in TYPES:
        raise ApiError(400, "UNKNOWN_TYPE")
    _check(event, ENVELOPE)
    _check(event, TYPES[etype])
    return event
