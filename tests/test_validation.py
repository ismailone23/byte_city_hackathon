import copy
import json
from pathlib import Path

import pytest

from nightwatch.validation import ApiError, parse_event

NIGHT0 = json.loads(
    (Path(__file__).parent.parent / "problem_set" / "Night_Watch_Night_0.json").read_text("utf-8")
)
EVENTS = {d["event"]["seq"]: d["event"] for d in NIGHT0["deliveries"]}
TRANSFER = EVENTS[6]


def code(event):
    raw = event if isinstance(event, (bytes, str)) else json.dumps(event)
    with pytest.raises(ApiError) as e:
        parse_event(raw if isinstance(raw, bytes) else raw.encode())
    return e.value.status, e.value.code


def mutate(path, value, base=TRANSFER):
    ev = copy.deepcopy(base)
    *parents, last = path.split(".")
    node = ev
    for p in parents:
        node = node[p]
    if value is KeyError:
        del node[last]
    else:
        node[last] = value
    return ev


def test_night0_events_are_valid():
    for ev in EVENTS.values():
        assert parse_event(json.dumps(ev).encode()) == ev


def test_unknown_extra_fields_ignored():
    parse_event(json.dumps(mutate("extra", {"x": 1})).encode())


def test_memo_optional_and_first_seen_nullable():
    parse_event(json.dumps(mutate("memo", KeyError)).encode())
    parse_event(json.dumps(mutate("memo", None)).encode())
    parse_event(json.dumps(mutate("counterparty.first_seen", "2026-01-31")).encode())


@pytest.mark.parametrize("raw", [b"{", b"[]", b"42", b"\xff"])
def test_malformed(raw):
    assert code(raw) == (400, "MALFORMED_JSON")


@pytest.mark.parametrize(
    "path,value,expected",
    [
        ("type", "WIRE", "UNKNOWN_TYPE"),
        ("type", KeyError, "MISSING_FIELD"),
        ("amount", KeyError, "MISSING_FIELD"),
        ("amount", None, "MISSING_FIELD"),
        ("counterparty.first_seen", KeyError, "MISSING_FIELD"),
        ("customer.home_geo", None, "MISSING_FIELD"),
        ("amount", True, "INVALID_FIELD"),  # bool is not a number
        ("amount", 0, "INVALID_FIELD"),
        ("amount", -5, "INVALID_FIELD"),
        ("amount", 10.5, "INVALID_FIELD"),
        ("amount", "15000", "INVALID_FIELD"),
        ("rail", "SWIFT", "INVALID_FIELD"),
        ("ts", "2026-12-10 23:20:00", "INVALID_FIELD"),
        ("ts", "2026-13-10T23:20:00+06:00", "INVALID_FIELD"),
        ("seq", "6", "INVALID_FIELD"),
        ("customer.segment", "VIP", "INVALID_FIELD"),
        ("counterparty.first_seen", "yesterday", "INVALID_FIELD"),
        ("memo", 7, "INVALID_FIELD"),
        ("counterparty", "X-771", "INVALID_FIELD"),
    ],
)
def test_field_errors(path, value, expected):
    assert code(mutate(path, value)) == (400, expected)


def test_login_success_must_be_bool():
    assert code(mutate("success", 0, EVENTS[2])) == (400, "INVALID_FIELD")


def test_config_account_balance_is_checked():
    ev = copy.deepcopy(EVENTS[1])
    ev["config"]["accounts"][0]["balance"] = "80000"
    assert code(ev) == (400, "INVALID_FIELD")
