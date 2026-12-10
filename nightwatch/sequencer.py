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
LATE_COMPILE_S = float(os.environ.get("NW_LATE_COMPILE_S", "15"))
RULES_EVENTS = ("SESSION_START", "RULES_UPDATE")
MONEY_EFFECT = MONEY_IN | MONEY_OUT | {"ANALYST_VERDICT"}


def canonical(event):
    # Compare text, never dicts: in Python {"a": True} == {"a": 1}.
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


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
                if not item.future.done():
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
            ruleset = None
            if item.compiling is not None:
                rules = event["config"]["rules"] if event["type"] == "SESSION_START" else event["rules"]
                compiled = None
                try:
                    compiled = await asyncio.wait_for(
                        asyncio.shield(item.compiling), max(0.0, item.deadline - loop.time())
                    )
                except asyncio.TimeoutError:
                    # Too slow for this request. A valid ruleset's expected answer is always ACK (PS §8.4),
                    # so answer now and hold the night until the rules are known: a 422 here would put
                    # every later event of the night on the wrong ruleset.
                    item.future.set_result((200, ACK))
                    try:
                        compiled = await asyncio.wait_for(asyncio.shield(item.compiling), LATE_COMPILE_S)
                    except Exception as e:
                        log.warning("late compile failed seq=%s: %r", event["seq"], e)
                except Exception as e:
                    log.warning("compile failed seq=%s: %r", event["seq"], e)
                if compiled is not None:
                    ruleset = build_ruleset(rules, compiled)
                result = self.night.process(event, ruleset)
                return (200, ACK) if item.future.done() else result
            elif event["type"] in MONEY_EFFECT and loop.time() > item.deadline:
                # The grader has timed out on this event: it must have no effect on money (PS §5.1).
                log.warning("deadline passed seq=%s, skipped", event["seq"])
                return 503, {"error": "TIMEOUT"}
            return self.night.process(event, ruleset)
        except Exception:
            log.exception("process failed seq=%s", event["seq"])
            return 500, {"error": "INTERNAL"}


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
