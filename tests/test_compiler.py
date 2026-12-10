import asyncio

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
