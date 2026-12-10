"""One night's bank state and the decision pipeline (PS §9–10). Pure and synchronous: ordering,
duplicates and rule compilation are handled by the sequencer, which calls `process` in seq order."""

from nightwatch.facts import Facts
from nightwatch.rules import facts_read, run_rules
from nightwatch.validation import MONEY_IN, MONEY_OUT, ApiError

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def build_ruleset(ruleset, compiled):
    """ruleset: the raw JSON ruleset; compiled: {rule id: compiled rule} or None if compilation failed."""
    enabled = sorted(
        (r for r in ruleset.get("rules", []) if r.get("enabled")), key=lambda r: (r["priority"], r["id"])
    )
    rules = [] if compiled is None else [{**compiled[r["id"]], "id": r["id"]} for r in enabled]
    reads = []
    for r in rules:
        facts_read(r["when"], reads)
    return {
        "default": ruleset["default"],
        "rules": rules,
        "facts": [n for n in reads if not n.startswith("event.")],
    }


class Night:
    def __init__(self, config):
        self.config = config
        self.owner = {a["account_id"]: a["customer_id"] for a in config["accounts"]}
        self.available = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.ruleset = None
        self.history = []  # every processed, valid, non-duplicate event in seq order
        self.holds = {}  # seq -> open hold
        self.frozen = set()
        self.holds_used = {}  # Dhaka "YYYY-MM-DDTHH" of event ts -> holds taken
        self.fraud_payees = set()

    def check_accounts(self, event):
        """400 UNKNOWN_ACCOUNT before the event takes a seq slot."""
        accounts = [event.get("account_id")] if event["type"] in MONEY_IN | MONEY_OUT else []
        if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
            accounts.append(event["counterparty"]["account_id"])
        if any(a not in self.available for a in accounts):
            raise ApiError(400, "UNKNOWN_ACCOUNT")

    def process(self, event, ruleset=None):
        """Apply one event. `ruleset` is the built ruleset for SESSION_START / RULES_UPDATE, or None
        if its compilation failed. Returns (status, body)."""
        etype = event["type"]
        status, body = 200, ACK
        if etype in ("SESSION_START", "RULES_UPDATE"):
            if ruleset is None:
                status, body = 422, {"error": "COMPILATION_FAILED"}
                if etype == "SESSION_START":  # night exists with no rules: the default for everything
                    self.ruleset = build_ruleset(event["config"]["rules"], None)
            else:
                self.ruleset = ruleset
        elif etype == "ANALYST_VERDICT":
            self._verdict(event)
        elif etype in MONEY_IN:
            body = self._money_in(event)
        elif etype in MONEY_OUT:
            body = self._money_out(event)
        self.history.append(event)
        return status, body

    def _money_in(self, event):
        self.available[event["account_id"]] += event["amount"]  # credited even into a frozen account
        return self._body(event, "APPROVE", ["NONE"], [], [], None)

    def _money_out(self, event):
        acct, amount = event["account_id"], event["amount"]
        if acct in self.frozen:
            return self._body(event, "DECLINE", ["ACCOUNT_FROZEN"], [], [], None)
        if self.available[acct] < amount:
            return self._body(event, "DECLINE", ["INSUFFICIENT_FUNDS"], [], [], None)

        facts = Facts(event, self.history, self.available, self.fraud_payees)
        rs = self.ruleset
        decision, reasons, matched = run_rules(rs["rules"], rs["default"], facts.get)
        fact_values = {n: facts.get(n) for n in rs["facts"]}

        hour = event["ts"][:13]
        if decision == "HOLD" and self.holds_used.get(hour, 0) >= self.config["hold_capacity_per_hour"]:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        actions = []
        if decision == "DECLINE" and any(
            r["then"]["decision"] == "DECLINE" and r["then"]["freeze"] for r in matched
        ):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        internal = (
            event["type"] == "TRANSFER" and event["rail"] == "INTERNAL"
        )  # an extra rail field elsewhere is just data
        internal_to = event["counterparty"]["account_id"] if internal else None
        if decision == "APPROVE":
            self.available[acct] -= amount
            if internal_to:
                self.available[internal_to] += amount
        elif decision == "HOLD":
            self.available[acct] -= amount
            self.holds[event["seq"]] = {"account": acct, "amount": amount, "internal_to": internal_to}
            self.holds_used[hour] = self.holds_used.get(hour, 0) + 1
        return self._body(event, decision, reasons, [r["id"] for r in matched], actions, fact_values)

    def _verdict(self, event):
        hold = self.holds.pop(event["ref_seq"], None)  # pop: a later verdict on it has no effect
        if hold:
            if event["verdict"] == "FRAUD":
                self.available[hold["account"]] += hold["amount"]
            elif hold["internal_to"]:
                self.available[hold["internal_to"]] += hold["amount"]
        if event["verdict"] == "FRAUD":
            ref = next((e for e in self.history if e["seq"] == event["ref_seq"]), None)
            if ref and ref["type"] == "TRANSFER":  # whatever we decided on it (PS §10.4)
                self.fraud_payees.add(ref["counterparty"]["account_id"])

    def _body(self, event, decision, reasons, matched, actions, facts):
        body = {
            "decision": decision,
            "reason_codes": reasons,
            "matched_rules": matched,
            "actions": actions,
            "balance_after": self.available[event["account_id"]],
        }
        if facts is not None:
            body["facts"] = facts
        shown = ", ".join(f"{k}={_show(v)}" for k, v in (facts or {}).items()) or "none"
        by = ", ".join(matched) or ("default" if facts is not None else "pipeline")
        body["explanation"] = f"{decision} by {by} ({', '.join(reasons)}); facts: {shown}."
        return body


def _show(v):
    return "null" if v is None else str(v).lower() if isinstance(v, bool) else str(v)
