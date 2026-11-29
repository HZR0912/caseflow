"""Per-sentence HTTP admissions and a single pre-transport budget for both model paths."""

import json
import os
import re
from collections import Counter
from decimal import Decimal

from core.errors import ApprovalError

from scripts.c8_paid import PER_SENTENCE, TOTAL

ROOT = "/v1/assistant/conversations"
ROUTE = "/v1/assistant/routing"
QUOTE = "/v1/procurement/quote"
FOLLOW = re.compile(ROOT + r"/([a-f0-9-]{36})/(turns|runs|proposals)")
PREPARE = "已明确采购使用人、商品与数量，准备新方案"


class Stop(ApprovalError):
    def __init__(self, code):
        super().__init__(409, "c8_" + code)


class Flow:
    def __init__(self, cases):
        self.turns = {s["id"]: (case, s, i) for case in cases for i, s in enumerate(case["turns"])}
        self.seen = set()
        self.sessions = {}
        self.keys = {}
        self.blocks = []

    def admit(self, method, path, sentence, body):
        if method in {"GET", "HEAD"}:
            return None
        if method != "POST" or sentence not in self.turns or not isinstance(body, dict):
            raise Stop("write_not_allowed")
        case, sample, index = self.turns[sentence]
        first = case["turns"][0]["id"]
        prior = case["turns"][index - 1]["id"] if index else None
        match = FOLLOW.fullmatch(path)
        if path == ROUTE and not index and body == {"text": sample["text"]}:
            phase = "route"
        elif (
            path == ROOT
            and not index
            and (first, "route") in self.seen
            and body == {"business_type": case["business"]}
        ):
            phase = "create"
        elif path == QUOTE and sample["end"] == "sheet" and (sentence, "prepare") in self.seen:
            phase = "quote"
            if body != {"item_id": "ci-seat", "quantity": sample["quantity"]}:
                raise Stop("quote_not_frozen")
        elif match and (first, "create") in self.seen:
            sid, phase = match.groups()
            if self.sessions.get(first, sid) != sid or (
                sid in self.sessions.values() and first not in self.sessions
            ):
                raise Stop("session_mismatch")
            if phase == "turns" and body.get("content") == sample["text"] and not body.get("facts"):
                if prior and (prior, "runs") not in self.seen:
                    raise Stop("prior_not_investigated")
            elif (
                phase == "runs"
                and (sentence, "turns") in self.seen
                and (body.get("turn_key") == self.keys[sentence])
            ):
                pass
            elif (
                phase == "turns"
                and body.get("content") == PREPARE
                and (sample["end"] == "sheet" and (sentence, "runs") in self.seen)
            ):
                phase = "prepare"
            elif phase == "proposals" and (sentence, "quote") in self.seen:
                pass
            else:
                raise Stop("request_not_frozen")
        else:
            raise Stop("write_not_allowed")
        if (sentence, phase) in self.seen:
            raise Stop("duplicate_request")
        self.seen.add((sentence, phase))
        if phase == "turns":
            self.sessions[first] = sid
            self.keys[sentence] = body["turn_key"]
        return phase


class Budget:
    def __init__(self, path, flow, unit, *, limit=TOTAL, amount_limit=None):
        self.path, self.flow, self.unit = path, flow, unit
        self.limit = limit
        self.amount_limit = unit * limit if amount_limit is None else amount_limit
        self.count = Counter()
        self.routes = Counter()
        self.failed = set()
        self.total = 0

    def log(self, **fields):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(fields, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def reserve(self, sentence, phase, reservation):
        if (
            sentence not in self.flow.turns
            or phase not in {"route", "runs"}
            or (sentence, phase) not in self.flow.seen
        ):
            raise Stop("unattributed_call")
        case, _, _ = self.flow.turns[sentence]
        if (
            sentence in self.failed
            or (phase == "route" and (self.routes[sentence] or case["route_mode"] != "model"))
            or self.count[sentence] >= PER_SENTENCE
            or self.total >= self.limit
            or self.unit * (self.total + 1) > self.amount_limit
            or not 0 <= reservation <= self.unit
        ):
            self.log(event="blocked", sentence=sentence, phase=phase)
            raise Stop("budget_or_attempt_exhausted")
        call = self.total + 1
        self.log(
            event="reserved",
            sentence=sentence,
            phase=phase,
            call=call,
            app_reservation_usd=str(reservation),
            structural_reservation_usd=str(self.unit),
        )
        self.total = call
        self.count[sentence] += 1
        self.routes[sentence] += phase == "route"
        return call

    async def invoke(self, sentence, phase, model, context, send):
        call = self.reserve(sentence, phase, model.reservation(context))
        try:
            reply = await send(context)
        except BaseException:
            self.failed.add(sentence)
            self.log(event="unknown", call=call, sentence=sentence, phase=phase)
            raise
        cost = model.cost(reply)
        if reply.finish_reason != "stop" or cost is None or cost > self.unit:
            self.failed.add(sentence)
        self.log(
            event="response",
            call=call,
            sentence=sentence,
            phase=phase,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            estimate_usd=str(cost) if cost is not None else None,
            finish_reason=reply.finish_reason,
        )
        return reply


def accounting(rows, sentence):
    held = [r for r in rows if r["sentence"] == sentence and r["event"] == "reserved"]
    received = [r for r in rows if r["sentence"] == sentence and r["event"] == "response"]
    known = len(held) == len(received) and all(r["estimate_usd"] is not None for r in received)
    return {
        "calls": len(held),
        "route_calls": sum(r["phase"] == "route" for r in held),
        "investigation_calls": sum(r["phase"] == "runs" for r in held),
        "usage_known": known,
        "input_tokens": sum(r["input_tokens"] for r in received) if known else None,
        "output_tokens": sum(r["output_tokens"] for r in received) if known else None,
        "estimate_usd": str(sum((Decimal(r["estimate_usd"]) for r in received), Decimal(0)))
        if known
        else None,
        "app_reservation_usd": str(
            sum((Decimal(r["app_reservation_usd"]) for r in held), Decimal(0))
        ),
        "structural_reservation_usd": str(
            sum((Decimal(r["structural_reservation_usd"]) for r in held), Decimal(0))
        ),
    }
