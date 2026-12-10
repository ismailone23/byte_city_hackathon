"""Per-session ordering, gap timeout, duplicates and request deadlines (PS §6, §8.4, §12).

Each request parses, then waits in `pending` until its seq is next. One pump per session drains
`pending` strictly in seq order, so a night's state is only ever touched by one event at a time.
"""

import asyncio
import json
import logging
import os

from nightwatch import compiler
from nightwatch.night import ACK, Night, build_ruleset
from nightwatch.validation import MONEY_IN, MONEY_OUT, ApiError, parse_event

log = logging.getLogger("nightwatch")

# Budget per request is 8 s (PS §12); keep a margin to send the response.
DEADLINE_S = float(os.environ.get("NW_DEADLINE_S", "7.3"))
LATE_MARGIN_S = 0.4  # time kept back to decide and answer once the wait for late rules ends
RULES_EVENTS = ("SESSION_START", "RULES_UPDATE")
MONEY_EFFECT = MONEY_IN | MONEY_OUT | {"ANALYST_VERDICT"}


def canonical(event):
    """The payload a duplicate must repeat: everything but received_at, which a redelivery may change
    (organizer clarification, 10 Dec). Compared as text, never dicts: in Python {"a": True} == {"a": 1}."""
    return json.dumps(
        {k: v for k, v in event.items() if k != "received_at"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


class Item:
    def __init__(self, event, canon, loop):
        self.event, self.canon = event, canon
        self.deadline = loop.time() + DEADLINE_S
        self.future = loop.create_future()
        rules = (
            event.get("config", {}).get("rules") if event["type"] == "SESSION_START" else event.get("rules")
        )
        self.compiling = compiler.start_ruleset(rules) if event["type"] in RULES_EVENTS else None


class Session:
    def __init__(self, config):
        self.night = Night(config)
        self.gap_s = config["gap_timeout_ms"] / 1000
        self.cursor = 1
        self.pending: dict[int, Item] = {}
        self.responses: dict[int, tuple] = {}  # seq -> (canonical payload, status, body)
        self.running = False
        self.gap_timer = None
        self.late_rules = None  # (compile task, raw ruleset) answered ACK but not yet compiled

    async def submit(self, event, canon):
        seq = event["seq"]
        if seq in self.responses:
            first, status, body = self.responses[seq]
            if first != canon:
                raise ApiError(409, "PAYLOAD_MISMATCH")
            return status, body
        if seq in self.pending:
            if self.pending[seq].canon != canon:
                raise ApiError(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(self.pending[seq].future)
        if seq < self.cursor:
            raise ApiError(409, "STALE_SEQ")  # the night moved past this seq without it
        self.night.check_accounts(event)
        item = Item(event, canon, asyncio.get_running_loop())
        self.pending[seq] = item
        self._kick()
        return await asyncio.shield(item.future)

    def _kick(self):
        if not self.running:
            self.running = True
            asyncio.ensure_future(self._pump())

    async def _pump(self):
        try:
            while self.cursor in self.pending:
                if self.gap_timer:
                    self.gap_timer.cancel()
                    self.gap_timer = None
                item = self.pending[self.cursor]
                result = await self._process(item)
                self.responses[self.cursor] = (item.canon, *result)
                del self.pending[self.cursor]
                self.cursor += 1
                item.future.set_result(result)
        finally:
            self.running = False
        if self.pending and self.gap_timer is None:
            # blocked on a missing seq: give it up after gap_timeout_ms (timer starts when we block)
            self.gap_timer = asyncio.get_running_loop().call_later(self.gap_s, self._give_up, self.cursor)

    def _give_up(self, seq):
        self.gap_timer = None
        if self.cursor == seq and seq not in self.pending:
            self.cursor += 1
        self._kick()

    async def _process(self, item):
        event, loop = item.event, asyncio.get_running_loop()
        try:
            if item.compiling is not None:
                return await self._rules_event(item, loop)
            if event["type"] in MONEY_OUT:
                await self._await_late_rules(item, loop)
            elif self.late_rules and self.late_rules[0].done():
                await self._await_late_rules(item, loop)
            if event["type"] in MONEY_EFFECT and loop.time() > item.deadline:
                # The grader has timed out on this event: it must have no effect on money (PS §5.1).
                log.warning("deadline passed seq=%s, skipped", event["seq"])
                return 503, {"error": "TIMEOUT"}
            return self.night.process(event)
        except Exception:
            log.exception("process failed seq=%s", event["seq"])
            return 500, {"error": "INTERNAL"}

    async def _rules_event(self, item, loop):
        event = item.event
        rules = event["config"]["rules"] if event["type"] == "SESSION_START" else event["rules"]
        self.late_rules = None  # a newer ruleset replaces one still compiling
        try:
            compiled = await self._wait_rules(item.compiling, loop)
        except asyncio.TimeoutError:
            # Too slow for this request. A valid ruleset's expected answer is always ACK (PS §8.4), and a
            # 422 would leave the rest of the night on the wrong rules. So: ACK in time, keep deciding
            # on the rules in force (the default after SESSION_START), and switch the moment they compile.
            interim = build_ruleset(rules, None) if event["type"] == "SESSION_START" else self.night.ruleset
            self.night.process(event, interim)
            self.late_rules = (item.compiling, rules)
            return 200, ACK
        except Exception as e:
            log.warning("compile failed seq=%s: %r", event["seq"], e)
            return self.night.process(event, None)
        return self.night.process(event, build_ruleset(rules, compiled))

    async def _wait_rules(self, task, loop):
        """Wait for a compile while the queue's budget lasts. The budget is re-read every 50 ms, because
        events arriving meanwhile (a new deadline, a newly revealed gap) can shrink it."""
        while not task.done():
            budget = self._rules_budget(loop)
            if budget <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait({task}, timeout=min(budget, 0.05))
        return task.result()

    def _rules_budget(self, loop):
        """Seconds the night can spend waiting for rules to compile: until just before the earliest
        deadline queued (PS §12), less one gap timeout for every seq still missing ahead of it (PS §6.2),
        since the queue waits on each gap in turn after this wait ends."""
        missing = max(self.pending) - self.cursor + 1 - len(self.pending)
        earliest = min(p.deadline for p in self.pending.values())
        return max(0.0, earliest - missing * self.gap_s - LATE_MARGIN_S - loop.time())

    async def _await_late_rules(self, item, loop):
        """Give a late ruleset as long as the queue's deadlines allow, then decide in time regardless."""
        if self.late_rules is None:
            return
        task, rules = self.late_rules
        try:
            compiled = await self._wait_rules(task, loop)
        except asyncio.TimeoutError:
            return
        except Exception as e:
            log.warning("late compile failed: %r", e)  # previous rules stay in force (RL §1.8)
            self.late_rules = None
            return
        self.night.ruleset = build_ruleset(rules, compiled)
        self.late_rules = None


class Registry:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    async def handle(self, raw: bytes):
        event = parse_event(raw)
        sid = event["session_id"]
        session = self.sessions.get(sid)
        if session is None:
            if event["type"] != "SESSION_START":
                raise ApiError(400, "UNKNOWN_SESSION")
            session = self.sessions[sid] = Session(event["config"])
        return await session.submit(event, canonical(event))
