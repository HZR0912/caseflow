"""Durable single-run-per-turn, bounded external reads, CAS publication and budget fencing."""

import asyncio
import json
import logging
from copy import copy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from core.assistant import draft_history, procurement_conversation
from core.assistant.evidence import SCHEMA_VERSION, EvidenceError
from core.assistant.explain import REASON_KINDS, describe
from core.assistant.model import bind_thinking_mode, model_output_cap
from core.assistant.model_diagnostics import (
    ModelResponseError,
    protocol_diagnostic,
    response_metadata,
)
from core.assistant.procurement_readiness import REASONS
from core.assistant.protocol import (
    MAX_MODEL_CALLS,
    MAX_OUTPUT_TOKENS,
    MAX_TOOL_CALLS,
    RUN_SECONDS,
    TOOL_SECONDS,
    Decision,
    Quote,
    Search,
)
from core.assistant.queries import check_text
from core.assistant.reasoning import project
from core.assistant.recovery_diagnostics import observation_summary, recovery_diagnostic
from core.assistant.routing import check_choice_search
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.tools.grant import GrantError


class Runs:
    def __init__(self, conversations, model, tools, settings):
        self.c, self.model, self.tools, self.settings = conversations, model, tools, settings

    async def row(self, conn, sid, key):
        return await (
            await conn.execute(
                "SELECT * FROM assistant_runs WHERE session_id=%s AND turn_key=%s", (sid, key)
            )
        ).fetchone()

    async def get(self, subject, sid, key):
        await self.c.get(subject, sid)
        async with self.c.approvals.connection() as conn, conn.transaction():
            row = await self.row(conn, sid, key)
            if not row:
                raise ApprovalError(404, "assistant_run_not_found")
            if row["status"] == "running" and row["lease_until"] <= datetime.now(UTC):
                # No paid automatic re-delivery after process loss. Reserved cost remains spent.
                await conn.execute(
                    "UPDATE assistant_runs SET status='waiting',mode='structured', "
                    "updated_at=now() WHERE session_id=%s AND turn_key=%s "
                    "AND status='running' AND lease_until<=now()",
                    (sid, key),
                )
                row = await self.row(conn, sid, key)
            session = await self.c.row(conn, subject, sid)
        current = session["version"] == row["source_version"]
        payload = self.c.open(subject, sid, row["payload"]) if row["payload"] and current else None
        if payload and payload.get("decision") and payload.get("schema_version") != SCHEMA_VERSION:
            payload = {
                "reason": "assistant_evidence_schema_changed",
                "decision": None,
                "observations": [],
                "message": "候选证据规则已更新，请保存新轮次重新查证；原申请与方案不受影响。",
            }
            row = {**row, "status": "waiting"}
        if payload and payload.get("observations"):
            started = perf_counter()
            progress = {"stage": "reauthorize", "completed_observations": 0}
            try:
                async with asyncio.timeout(TOOL_SECONDS):
                    await self.tools.reauthorize(payload["observations"], progress)
                progress["stage"] = "validate_current"
                await self.validate_current(subject, sid, row["source_version"])
            except (
                ApprovalError,
                GrantError,
                HTTPException,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                TypeError,
                KeyError,
            ) as exc:
                diagnostic = recovery_diagnostic(exc, progress, perf_counter() - started)
                logging.getLogger("caseflow.assistant.recovery").warning(
                    "recovery_rejected=%s", json.dumps(diagnostic)
                )
                payload = {
                    "reason": "assistant_evidence_changed_or_unavailable",
                    "recovery_diagnostic": diagnostic,
                    # Execution metadata survives rejection; source values and the
                    # candidate remain hidden pending successful reauthorization.
                    "model_responses": payload.get("model_responses", []),
                    "observation_summary": observation_summary(payload["observations"]),
                    "decision": None,
                    "observations": [],
                    "message": "原查证依据已过期、变化或当前无法读取，请保存新轮次重新查证。",
                }
                row = {**row, "status": "waiting"}
        if current and payload and payload.get("recovery_diagnostic"):
            async with self.c.approvals.connection() as conn:
                session = await self.c.row(conn, subject, sid)
            current = session["version"] == row["source_version"]
            if not current:
                payload = None
        return {
            "turn_key": key,
            "source_version": row["source_version"],
            "status": row["status"] if current else "stale",
            "mode": row["mode"],
            "provider": row["provider"],
            "model": row["model"],
            "result": payload,
            "reason": None
            if payload or row["status"] == "running"
            else "run_interrupted_start_new_turn",
            "usage": {
                "model_calls": row["model_calls"],
                "tool_calls": row["tool_calls"],
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "known": row["usage_known"],
                "reserved_usd": str(row["reserved_usd"]),
                "reported_estimate_usd": str(row["reported_cost_usd"]),
            },
        }

    async def validate_current(self, subject, sid, version):
        view = await self.c.get(subject, sid)
        self.c.version(view, version)

    async def reserve(self, subject, sid, key, context):
        amount = self.model.reservation(context) if self.model.paid else Decimal(0)
        async with (
            self.c.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            session = await self.c.row(conn, subject, sid, lock=True)
            row = await self.row(conn, sid, key)
            self.c.version(session, row["source_version"])
            if row["status"] != "running" or row["lease_until"] <= datetime.now(UTC):
                raise ApprovalError(409, "assistant_run_expired")
            if row["model_calls"] >= MAX_MODEL_CALLS or row["reserved_usd"] + amount > Decimal(
                str(self.settings.assistant_round_usd)
            ):
                raise ApprovalError(409, "assistant_model_budget_exhausted")
            # Uncapped use still records each run's reservation and usage below;
            # only the cumulative ledger comparison is skipped.
            if self.model.paid and not self.model.uncapped():
                budget = self.settings.assistant_budget_id
                cap = Decimal(str(self.settings.assistant_budget_usd))
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    ("assistant-budget:" + budget,),
                )
                await conn.execute(
                    "INSERT INTO assistant_model_budgets(budget_id,cap_usd) "
                    "VALUES(%s,%s) ON CONFLICT DO NOTHING",
                    (budget, cap),
                )
                saved = await (
                    await conn.execute(
                        "SELECT * FROM assistant_model_budgets WHERE budget_id=%s FOR UPDATE",
                        (budget,),
                    )
                ).fetchone()
                if saved["cap_usd"] != cap:
                    raise ApprovalError(409, "assistant_budget_configuration_changed")
                if saved["reserved_usd"] + amount > cap:
                    raise ApprovalError(409, "assistant_total_budget_exhausted")
                await conn.execute(
                    "UPDATE assistant_model_budgets SET reserved_usd=reserved_usd+%s "
                    "WHERE budget_id=%s",
                    (amount, budget),
                )
            await conn.execute(
                "UPDATE assistant_runs SET model_calls=model_calls+1,reserved_usd=reserved_usd+%s "
                "WHERE session_id=%s AND turn_key=%s",
                (amount, sid, key),
            )
            await self.c.event(
                conn,
                sid,
                "model_requested",
                {"turn_key": key, "mode": self.model.mode, "provider": self.model.name},
            )
        return amount

    async def usage(self, sid, key, reply, reserved):
        known = (
            reply is not None and reply.input_tokens is not None and reply.output_tokens is not None
        )
        cost = self.model.cost(reply) if known and self.model.paid else Decimal(0)
        async with self.c.approvals.connection() as conn:
            await conn.execute(
                "UPDATE assistant_runs SET input_tokens=input_tokens+%s, "
                "output_tokens=output_tokens+%s,usage_known=usage_known AND %s, "
                "reported_cost_usd=reported_cost_usd+%s WHERE session_id=%s AND turn_key=%s",
                (
                    reply.input_tokens if known else 0,
                    reply.output_tokens if known else 0,
                    known,
                    cost or 0,
                    sid,
                    key,
                ),
            )
        if reply is None:
            return
        if self.model.paid and (
            not known
            or cost is None
            or cost > reserved
            or reply.output_tokens > model_output_cap(self.model, MAX_OUTPUT_TOKENS)
        ):
            raise ApprovalError(409, "assistant_usage_unverifiable_stop")

    async def tool_event(self, subject, sid, key, query, observation=None, failed=False):
        async with (
            self.c.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            session = await self.c.row(conn, subject, sid, lock=True)
            run = await self.row(conn, sid, key)
            self.c.version(session, run["source_version"])
            if run["status"] != "running" or run["lease_until"] <= datetime.now(UTC):
                raise ApprovalError(409, "assistant_run_expired")
            if not observation and not failed:
                if run["tool_calls"] >= MAX_TOOL_CALLS:
                    raise ApprovalError(409, "assistant_tool_budget_exhausted")
                await conn.execute(
                    "UPDATE assistant_runs SET tool_calls=tool_calls+1 "
                    "WHERE session_id=%s AND turn_key=%s",
                    (sid, key),
                )
            await self.c.event(
                conn,
                sid,
                "query_failed"
                if failed
                else "query_observed"
                if observation
                else "query_requested",
                {
                    "turn_key": key,
                    "tool": query.tool,
                    **(
                        {"reference": observation["ref"], "effect": observation["effect"]}
                        if observation
                        else {}
                    ),
                },
            )

    async def finish(self, subject, sid, key, payload, status, mode):
        async with (
            self.c.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            session = await self.c.row(conn, subject, sid, lock=True)
            row = await self.row(conn, sid, key)
            if session["version"] != row["source_version"] or row["status"] != "running":
                status, payload = (
                    "stale",
                    {"reason": "newer_turn_or_run_interruption", "observations": []},
                )
            await conn.execute(
                "UPDATE assistant_runs SET status=%s,mode=%s,payload=%s,updated_at=now() "
                "WHERE session_id=%s AND turn_key=%s",
                (status, mode, self.c.seal(subject, sid, payload), sid, key),
            )
            await self.c.event(
                conn,
                sid,
                "assistant_completed" if status == "completed" else "assistant_waiting",
                {"turn_key": key, "mode": mode, "status": status, "reason": payload.get("reason")},
            )

    async def requested_quote(self, subject, sid, key, version, state, observations):
        from core.assistant.procurement_draft import check_preconditions, plan

        await self.c.approvals.require(subject, "approval.create")
        try:
            _, _, _, allocation = await plan(self.c.approvals, subject, state, read_only=True)
        except ApprovalError as exc:
            if exc.detail != "assistant_procurement_condition_not_met":
                raise
            return REASONS["condition_not_met"] + "本轮未取正式报价，申请未提交。"
        if allocation["status"] != "ready":
            return allocation["reason"] + "本轮未取正式报价，申请未提交。"

        async def observe(query):
            await self.tool_event(subject, sid, key, query)
            try:
                kwargs = {"draft_quote_version": version} if query.tool == "quote" else {}
                value = await self.tools.call(query, observations, **kwargs)
            except Exception:
                await self.tool_event(subject, sid, key, query, failed=True)
                raise
            value = self.observation(query, value, len(observations) + 1)
            observations.append(value)
            await self.tool_event(subject, sid, key, query, value)
            return value["items"]

        lines = allocation["lines"]
        catalog = await observe(Search(tool="catalog", query=""))
        refs = {
            item["data"]["item_id"]: item["ref"]
            for item in catalog
            if item["data"]["currency"] == "CNY"
        }
        if any(line["item_id"] not in refs for line in lines):
            raise ApprovalError(409, "assistant_catalog_changed")
        total, details = 0, []
        for line, assignment in zip(lines, allocation["assignment_lines"], strict=True):
            item, quantity = line["item_id"], line["purchase"]
            if not quantity:
                details.append(f"{item} 复用 {line['reuse']} 席，无需取价")
                continue
            issued = await observe(Quote(tool="quote", ref=refs[item], quantity=quantity))
            quote = issued[0]["data"]
            cents = quote["total_cents"]
            until = datetime.fromtimestamp(quote["expires_at"], ZoneInfo("Asia/Shanghai"))
            total += cents
            details.append(
                f"{item} 新购 {quantity} 席 ¥{cents / 100:,.2f}"
                + (f"，复用 {line['reuse']} 席" if line["reuse"] else "")
                + f"，拟指定 {assignment['assigned']} 席，暂不指定 {assignment['pending']} 席"
                + f"，报价有效至北京时间 {until:%Y-%m-%d %H:%M}"
            )
        try:
            await check_preconditions(self.c.approvals, subject, state, total=total)
        except ApprovalError as exc:
            if exc.detail != "assistant_procurement_condition_not_met":
                raise
            return REASONS["condition_not_met"] + "未生成可提交方案，申请未提交。"
        cap = state.get("budget_cents")
        over = f"，超过预算 ¥{(total - cap) / 100:,.2f}" if cap is not None and total > cap else ""
        label = (
            "供应商正式报价："
            if any(line["purchase"] for line in lines)
            else "无需向供应商取正式报价："
        )
        return label + "；".join(details) + f"。新增合计 ¥{total / 100:,.2f}{over}。申请未提交。"

    @staticmethod
    def observation(query, value, ordinal):
        ref = f"e{ordinal}"
        result = {
            **value,
            "query": query.model_dump(mode="json"),
            "ref": ref,
            "items": [
                {"ref": f"{ref}.{i}", "kind": value["kind"], "data": item}
                for i, item in enumerate(value["items"])
            ],
        }
        if len(json.dumps(result, ensure_ascii=False).encode()) > 10000:
            raise ApprovalError(409, "assistant_observation_budget_exhausted")
        return result

    async def start(self, subject, sid, body):
        local = copy(self)
        local.model = bind_thinking_mode(self.model, body.thinking_mode)
        return await local._start(subject, sid, body)

    async def _start(self, subject, sid, body):
        view = await self.c.get(subject, sid, business_context=True)
        key = str(body.turn_key)
        # First execution fixes the preference. Replays still address the saved turn.
        fingerprint = digest(body.model_dump(mode="json", exclude={"thinking_mode"}))
        async with (
            self.c.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await self.c.row(conn, subject, sid, lock=True)
            prior = await self.row(conn, sid, key)
            if prior:
                if prior["input_hash"] != fingerprint:
                    raise ApprovalError(409, "assistant_run_key_payload_mismatch")
                replay = True
            else:
                replay = False
                self.c.version(row, body.expected_version)
                turn = await (
                    await conn.execute(
                        "SELECT * FROM assistant_turns WHERE session_id=%s AND turn_key=%s",
                        (sid, key),
                    )
                ).fetchone()
                if not turn or turn["version"] != body.expected_version:
                    raise ApprovalError(409, "assistant_run_requires_current_saved_turn")
                user = self.c.open(subject, sid, turn["content"])
                if user.get("operation_kind") == draft_history.RESTORE:
                    raise ApprovalError(409, "assistant_run_requires_current_saved_turn")
                await conn.execute(
                    "INSERT INTO assistant_runs(session_id,turn_key,source_version,input_hash,"
                    "status,mode,provider,model,lease_until) "
                    "VALUES(%s,%s,%s,%s,'running',%s,%s,%s,%s)",
                    (
                        sid,
                        key,
                        body.expected_version,
                        fingerprint,
                        self.model.mode,
                        self.model.name,
                        self.model.model,
                        datetime.now(UTC) + timedelta(seconds=RUN_SECONDS + 15),
                    ),
                )
        if replay:
            return await self.get(subject, sid, key)
        observations = []
        result = None
        diagnostic = None
        model_responses = []
        reason = None
        status = "waiting"
        mode = self.model.mode
        decision = None
        direct_answer = None
        history = []
        selected = user.get("selected_content")
        try:
            check_text(user)
            if selected is not None:
                user["content"] = user.pop("selected_content")

            history_bytes = 0
            for previous in reversed(view["active_turns"]):
                if (
                    previous["version"] >= body.expected_version
                    or previous.get("facts")
                    or previous.get("business_clarification")
                ):
                    continue
                content = previous["content"]
                size = len(content.encode("utf-8"))
                if len(history) == 5 or history_bytes + size > 1200:
                    break
                history.append(content)
                history_bytes += size
            history.reverse()
            check_text(history)
            if user.get("business_clarification"):
                raise ApprovalError(409, "assistant_business_change_requires_new_conversation")
            if user.get("procurement_recipient_scope_blocked"):
                raise ApprovalError(409, "assistant_procurement_recipient_scope_blocked")
            requirement = view.get("requirement_state", {})
            structured_procurement = view["business_type"] == "procurement" and bool(
                requirement.get("intent")
            )
            explicitly_requested_quote = view["business_type"] == "procurement" and user.get(
                "requested_draft_quote"
            )
            if (
                view["business_type"] == "procurement"
                and requirement.get("ask")
                and not explicitly_requested_quote
            ):
                raise ApprovalError(409, "assistant_procurement_clarification_required")
            reason = self.model.readiness()
            if explicitly_requested_quote:
                async with asyncio.timeout(RUN_SECONDS):
                    direct_answer = await self.requested_quote(
                        subject, sid, key, body.expected_version, requirement, observations
                    )
                status, mode, reason = "completed", "structured", None
            elif not reason:
                seen = set()
                async with asyncio.timeout(RUN_SECONDS):
                    for _ in range(MAX_MODEL_CALLS):
                        await self.validate_current(subject, sid, body.expected_version)
                        context = {
                            "business": view["business_type"],
                            "user": user,
                            "observations": observations,
                            "limits": {"remaining_tools": MAX_TOOL_CALLS - len(seen)},
                            "server_clock": {
                                "timezone": "Asia/Shanghai",
                                "date": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
                            },
                        }
                        if structured_procurement:
                            context["procurement_quote_enabled"] = False
                        if view["business_type"] == "procurement":
                            procurement_context = procurement_conversation.model_context(view)
                            if any(
                                v is not None and v != [] and v is not False
                                for v in procurement_context.values()
                            ):
                                context["procurement_context"] = procurement_context
                            # The turn stores internal state for readback. Only its bounded
                            # public projection belongs in a model prompt.
                            context["user"] = {
                                k: user[k] for k in ("content", "facts", "provenance") if k in user
                            }
                        if history:
                            context["history"] = history
                        if view["business_type"] in {"procurement", "onboarding"}:
                            context["limits"]["remaining_model_calls"] = MAX_MODEL_CALLS - _
                        if view["business_type"] == "onboarding":
                            from core.assistant.onboarding_options import MODEL_READ_GUIDE

                            context["onboarding_read_guide"] = MODEL_READ_GUIDE
                            if "采购" in user["content"]:
                                context["onboarding_purchase_guide"] = (
                                    "附带采购先只引用人员、模板与商品的观察事实；"
                                    "数量、用途在后续方案核对。不输出 user 来源事实，"
                                    "除非该键已实际存在于 user.facts；原文提到不等于已保存 facts。"
                                    "本轮最多三次模型调用：先批量查询 people/catalog，"
                                    "再用已有 ref 批量查询 templates 和需要的 licenses；"
                                    "第三次只根据已有观察提出 prepare_onboarding 候选，"
                                    "不再新增查询。真实报价留到原采购方案核验，"
                                    "不得声称尚未执行的采购预演已完成。"
                                )
                        if view["business_type"] in {"offboarding", "role_change"}:
                            from core.assistant.personnel_context import MODEL_READ_GUIDE

                            context["personnel_read_guide"] = MODEL_READ_GUIDE
                        reserved = await self.reserve(subject, sid, key, context)
                        reply = None
                        try:
                            async with asyncio.timeout(12):
                                reply = await self.model.complete(context)
                        finally:
                            await self.usage(sid, key, reply, reserved)
                        model_responses.append(
                            {
                                "call": len(model_responses) + 1,
                                **response_metadata(
                                    reply.content, reply.finish_reason, reply.response_bytes
                                ),
                                "protocol": "pending",
                            }
                        )
                        # 混合步骤归一化：queries 非空 + 至少一个结论字段时，只保留查询。
                        next_decision = None
                        dropped = None
                        try:
                            parsed = json.loads(reply.content)
                        except (json.JSONDecodeError, TypeError):
                            parsed = None
                        # Invalid JSON still goes through the existing parse diagnostics.
                        # Even valid JSON cannot be accepted if the provider hit its cap.
                        if reply.finish_reason == "length" and parsed is not None:
                            model_responses[-1].update(protocol="rejected")
                            raise ValueError("model_output_truncated")
                        if (
                            view["business_type"] == "procurement"
                            and isinstance(parsed, dict)
                            and set(parsed) == {"procurement_read"}
                            and parsed["procurement_read"] in procurement_conversation.READ_TOPICS
                        ):
                            topic = parsed["procurement_read"]
                            direct_answer = (
                                await procurement_conversation.recipient_scope(
                                    self.c.approvals, subject
                                )
                                if topic == "recipient_scope"
                                else procurement_conversation.semantic_answer(topic, view)
                            )
                            model_responses[-1].update(
                                protocol="validated", queries=[], evidence=[], candidate_action=None
                            )
                            status = "completed"
                            break
                        if (
                            isinstance(parsed, dict)
                            and isinstance(parsed.get("queries"), list)
                            and len(parsed["queries"]) > 0
                        ):
                            conclusion_fields = [
                                "candidate",
                                "questions",
                                "facts",
                                "procurement_goal",
                                "personnel_goal",
                            ]
                            found = [f for f in conclusion_fields if parsed.get(f)]
                            if found:
                                normalized = {
                                    "intent": parsed.get("intent"),
                                    "queries": parsed["queries"],
                                }
                                try:
                                    next_decision = Decision.model_validate(normalized)
                                    dropped = found
                                except ValidationError:
                                    pass
                        if next_decision is None:
                            next_decision = Decision.model_validate_json(reply.content)
                        decision = next_decision
                        if dropped:
                            model_responses[-1].update(
                                protocol="validated_queries_only",
                                queries=[
                                    {"tool": q.tool, "ref": getattr(q, "ref", None)}
                                    for q in decision.queries
                                ],
                                dropped=dropped,
                            )
                        else:
                            model_responses[-1].update(
                                protocol="validated",
                                queries=[
                                    {"tool": q.tool, "ref": getattr(q, "ref", None)}
                                    for q in decision.queries
                                ],
                                candidate_action=decision.candidate.action
                                if decision.candidate
                                else None,
                                evidence=decision.candidate.evidence if decision.candidate else [],
                            )
                        if decision.intent != view["business_type"]:
                            raise ApprovalError(
                                422, "assistant_business_change_requires_new_conversation"
                            )
                        if not decision.queries:
                            result = project(
                                decision, view["business_type"], user, observations, history=history
                            )
                            if result.get("personnel_draft"):
                                draft = result["personnel_draft"]
                                draft["request"]["model_source"] = dict(
                                    turn_key=key,
                                    source_version=body.expected_version,
                                    evidence=draft["evidence"],
                                    draft_digest=digest(draft["request"]),
                                )
                            status = "completed"
                            break
                        for query in decision.queries:
                            if selected is not None:
                                check_choice_search(selected, query)
                            signature = digest(query.model_dump(mode="json"))
                            if signature in seen:
                                raise ApprovalError(409, "assistant_repeated_query_stopped")
                            seen.add(signature)
                            await self.tool_event(subject, sid, key, query)
                            try:
                                async with asyncio.timeout(TOOL_SECONDS):
                                    value = await self.tools.call(query, observations)
                                if selected is not None:
                                    check_choice_search(selected, query, value["items"])
                            except Exception:
                                await self.tool_event(subject, sid, key, query, failed=True)
                                raise
                            # Issued only after actual authorized service completion.
                            value = self.observation(query, value, len(observations) + 1)
                            observations.append(value)
                            await self.tool_event(subject, sid, key, query, value)
                    else:
                        reason = "assistant_model_call_limit"
            else:
                mode = "structured"
        except ApprovalError as exc:
            if isinstance(exc, EvidenceError):
                diagnostic = exc.diagnostic
            if exc.status in (403, 404, 410):
                # No unauthorized cached observation is returned or published.
                reason = "assistant_query_denied"
                observations = []
            else:
                reason = exc.detail
            if reason == "assistant_usage_unverifiable_stop":
                mode = "structured"
        except (GrantError, HTTPException):
            reason = "assistant_query_denied"
            observations = []
        except (httpx.HTTPError, TimeoutError):
            reason = "model_or_tool_unavailable"
            mode = "structured"
        except ModelResponseError as exc:
            diagnostic = exc.diagnostic
            model_responses.append(
                {"call": len(model_responses) + 1, "protocol": "rejected", "diagnostic": diagnostic}
            )
            reason = "model_protocol_invalid"
            mode = "structured"
        except ValidationError as exc:
            diagnostic = protocol_diagnostic(reply, exc)
            model_responses[-1].update(protocol="rejected", diagnostic=diagnostic)
            reason = "model_protocol_invalid"
            mode = "structured"
        except (ValueError, TypeError, KeyError, IndexError):
            reason = "model_protocol_invalid"
            mode = "structured"
        if (
            view["business_type"] == "procurement"
            and selected is None
            and not (result or {}).get("candidate")
            and any(
                o["tool"] == "catalog" and o["query"].get("query") and not o["items"]
                for o in observations
            )
            and not any(
                o["tool"] == "catalog" and o["query"].get("query") == "" for o in observations
            )
        ):
            query = Search(tool="catalog", query="")
            try:
                async with self.c.approvals.connection() as conn:
                    run = await self.row(conn, sid, key)
                if run["tool_calls"] < MAX_TOOL_CALLS:
                    await self.tool_event(subject, sid, key, query)
                    try:
                        async with asyncio.timeout(TOOL_SECONDS):
                            value = await self.tools.call(query, observations)
                        ref = "e" + str(len(observations) + 1)
                        value = {
                            **value,
                            "query": query.model_dump(mode="json"),
                            "ref": ref,
                            "items": [
                                {"ref": f"{ref}.{i}", "kind": value["kind"], "data": item}
                                for i, item in enumerate(value["items"])
                            ],
                        }
                        if len(json.dumps(value, ensure_ascii=False).encode()) > 10000:
                            raise ApprovalError(409, "assistant_observation_budget_exhausted")
                        await self.tool_event(subject, sid, key, query, value)
                        observations.append(value)
                    except Exception:
                        await self.tool_event(subject, sid, key, query, failed=True)
                        raise
            except Exception:
                logging.getLogger(__name__).warning("explanation_catalog_failed")
        try:
            allowed_businesses = []
            if REASON_KINDS.get(reason) == "business_changed":
                allowed_businesses = [
                    business
                    for business, capability in (await self.c.capabilities(subject)).items()
                    if capability["can_start"]
                ]
            explanation = describe(
                view["business_type"],
                user,
                history,
                observations,
                decision,
                result,
                reason,
                status,
                allowed_businesses,
                datetime.now(ZoneInfo("Asia/Shanghai")).date(),
            )
        except Exception:
            logging.getLogger(__name__).warning("explanation_failed")
            explanation = None
        if direct_answer:
            explanation = {
                "kind": "procurement_answer",
                "summary": direct_answer,
                "headline": direct_answer,
                "facts": [],
                "next": "",
                "self_reference": False,
            }
        payload = {
            "explanation": explanation,
            "schema_version": SCHEMA_VERSION,
            "diagnostic": diagnostic,
            "model_responses": model_responses,
            "reason": reason,
            "decision": result,
            "observations": observations,
            "message": direct_answer
            or (
                "结构化办理模式：可继续明确业务字段；本轮未完成模型查证。"
                if mode == "structured"
                else "候选建议仅供核对，生成方案并明确确认前不会提交或执行。"
            ),
        }
        await self.finish(subject, sid, key, payload, status, mode)
        return await self.get(subject, sid, key)
