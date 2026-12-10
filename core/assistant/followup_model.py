"""An isolated post-submission explanation protocol; no plan compiler or write tool."""

import asyncio
import json
import re
from decimal import Decimal
from typing import Literal

import httpx
from pydantic import Field, ValidationError

from core.assistant import model_trace
from core.assistant.followup import Followup
from core.assistant.model import ConfiguredModel, model_output_cap, thinking_body
from core.assistant.model_diagnostics import ModelResponseError, response_metadata
from core.assistant.protocol import MAX_INPUT_BYTES, MAX_OUTPUT_TOKENS
from core.errors import ApprovalError
from core.graph.contracts import StrictModel


class Explanation(StrictModel):
    schema_version: Literal[1]
    state: str = Field(max_length=100)
    fact_version: str = Field(min_length=64, max_length=64)
    message: str = Field(min_length=1, max_length=600)
    next_action: str = Field(max_length=100)
    delivered_seats: int | None
    remaining_seats: int | None
    evidence: list[
        Literal["progress", "delivery", "payments", "effects", "approval", "aftercare"]
    ] = Field(min_length=1)


def verified_refund(facts):
    if facts["progress"]["state"] == "unknown":
        return False
    summary = facts.get("aftercare_summary") or {}
    if summary.get("settled_refund_seats", 0) > 0:
        return True
    payments = facts["business"].get("payments") or {}
    return (
        payments.get("basis") == "original_supplier_receipt_and_ledger"
        and not payments.get("has_unknown")
        and payments.get("confirmed_refunded_cents", 0) > 0
    )


class FollowupModel(ConfiguredModel):
    def envelope(self, context):
        system = (
            "你是CaseFlow提交后的跟进解释助手，只输出schema JSON。输入是当前授权业务事实，"
            "没有私聊和可执行工具。只解释事实，不执行或批准，不编造通知/转人工。"
            "未知结果必须待原键核对，超时不证明订单不存在或付款失败，不能建议换键重购。"
            "部分交付须明确已完成和剩余数量，保留原订单/已付/席位，建议进入原补正流程，"
            "补正仍需明确确认及原审批，零元也不能跳过。next_action只选allowed_actions中id。"
            "state复制facts.progress.state，fact_version复制顶层fact_version。"
            "delivered_seats和remaining_seats逐字复制verified_counts的对应值，不能自行置null。"
            "remaining_seats表示申请席位减已确认交付席位，不是付款结论；未知状态也照抄数量。"
            "partial状态选择review_remaining；unknown状态选择reconcile，仍须属于allowed_actions。"
            "aftercare_summary是已核实的售后事实。仅在有结清退款证据且不是unknown时可说已退款；"
            "待核定不是已退款，金额按事实的分数表达，不猜测金额、席数或人员。"
            "输出简洁中文message，不输出思维链、URL、代码、凭据。"
            + json.dumps(Explanation.model_json_schema(), ensure_ascii=False)
        )
        body = dict(
            model=self.provider.model,
            temperature=0,
            max_tokens=MAX_OUTPUT_TOKENS,
            response_format={"type": "json_object"},
            messages=[
                dict(role="system", content=system),
                dict(role="user", content=json.dumps(context, ensure_ascii=False)),
            ],
        )
        body = thinking_body(self.provider, self.thinking_mode, MAX_OUTPUT_TOKENS, body)
        size = len(json.dumps(body, ensure_ascii=False).encode())
        if size > MAX_INPUT_BYTES:
            raise ApprovalError(409, "assistant_context_budget_exhausted")
        return body, size + 1024


class Explanations:
    def __init__(self, conversations, model, settings):
        self.c, self.model, self.settings = conversations, model, settings
        self.followup = Followup(conversations)

    async def explain(self, subject, sid, kind, rid, key, expected):
        facts, version, _ = await self.followup.facts(subject, sid, kind, rid)
        if version != expected:
            raise ApprovalError(409, "assistant_followup_action_stale")
        delivery = facts["business"].get("delivery") or {}
        delivered = delivery.get("delivered_seats")
        remaining = delivery["expected_seats"] - delivered if delivered is not None else None
        context = dict(
            facts=facts,
            fact_version=version,
            schema_version=1,
            verified_counts=dict(delivered_seats=delivered, remaining_seats=remaining),
        )
        # Single paid call per explicitly requested explanation. No background retry.
        async with self.c.approvals.connection() as conn, conn.transaction():
            await self.c.row(conn, subject, sid, lock=True)
            prior = await (
                await conn.execute(
                    "SELECT * FROM assistant_followup_explanations "
                    "WHERE session_id=%s AND explanation_key=%s",
                    (sid, key),
                )
            ).fetchone()
            if prior:
                if (prior["request_kind"], prior["request_id"], prior["fact_version"]) != (
                    kind,
                    rid,
                    version,
                ):
                    raise ApprovalError(409, "assistant_explanation_key_conflict")
                return (
                    self.c.open(subject, sid, prior["payload"])
                    if prior["payload"]
                    else dict(
                        mode="unavailable",
                        reason="explanation_in_progress_or_interrupted",
                        message="解释正在生成或已中断；当前业务进度仍可读取，不会自动重复调用模型。",
                    )
                )
            unavailable = self.model.readiness()
            amount = (
                self.model.reservation(context)
                if not unavailable and self.model.paid
                else Decimal(0)
            )
            if amount > Decimal(str(self.settings.assistant_round_usd)):
                raise ApprovalError(409, "assistant_model_budget_exhausted")
            if amount and not self.model.uncapped():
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
                if saved["cap_usd"] != cap or saved["reserved_usd"] + amount > cap:
                    raise ApprovalError(409, "assistant_total_budget_exhausted")
                await conn.execute(
                    "UPDATE assistant_model_budgets SET reserved_usd=reserved_usd+%s "
                    "WHERE budget_id=%s",
                    (amount, budget),
                )
            await conn.execute(
                "INSERT INTO assistant_followup_explanations"
                "(session_id,explanation_key,request_kind,request_id,"
                "fact_version,status,reserved_usd) "
                "VALUES(%s,%s,%s,%s,%s,'running',%s)",
                (sid, key, kind, rid, version, amount),
            )
        result = dict(
            mode="unavailable",
            reason=unavailable,
            fact_version=version,
            message="模型解释暂不可用；当前业务事实及原办理流程可继续读取。",
            usage=dict(model_calls=0, reserved_usd=str(amount)),
        )
        trace_scope = None
        if not unavailable:
            reply = None
            metadata = None
            rejection = "provider_failure"
            try:
                with model_trace.outbound("followup_explain") as trace_scope:
                    timeout_s = min(
                        60, max(12, getattr(getattr(self.model, "provider", None), "timeout_s", 12))
                    )
                    # Let HTTPX report its timeout before the outer deadline cancels the request.
                    async with asyncio.timeout(timeout_s + 2):
                        reply = await self.model.complete(context)
                cost = self.model.cost(reply) if self.model.paid else Decimal(0)
                metadata = response_metadata(
                    reply.content, reply.finish_reason, reply.response_bytes
                )
                rejection = "incomplete_finish"
                if reply.finish_reason != "stop":
                    raise ValueError("model_explanation_incomplete")
                if self.model.paid and (
                    cost is None
                    or cost > amount
                    or reply.output_tokens > model_output_cap(self.model, MAX_OUTPUT_TOKENS)
                ):
                    raise ApprovalError(409, "assistant_usage_unverifiable_stop")
                rejection = "strict_schema"
                parsed = Explanation.model_validate_json(reply.content)
                for matches, classification in (
                    (parsed.state == facts["progress"]["state"], "state_mismatch"),
                    (parsed.fact_version == version, "version_mismatch"),
                    (
                        parsed.next_action in {a["id"] for a in facts["allowed_actions"]},
                        "action_mismatch",
                    ),
                    (
                        (parsed.delivered_seats, parsed.remaining_seats) == (delivered, remaining),
                        "quantity_mismatch",
                    ),
                ):
                    if not matches:
                        rejection = classification
                        raise ValueError("model_fact_or_action_mismatch")
                rejection = "unsafe_text"
                self.c.safe(parsed.message)
                rejection = "unsupported_claim"
                for sentence in re.split(r"[。；;！!？?，]|(?<!\d),|,(?!\d)", parsed.message):
                    prohibited = r"已通知|已转人工|已重试|已确认接收"
                    if not verified_refund(facts):
                        prohibited += r"|已(?:经)?退款"
                    if parsed.state == "unknown":
                        prohibited += (
                            r"|已(?:经)?(?:成功|完成)|换.{0,8}键|重新购买|付款失败|订单不存在"
                        )
                    if re.search(prohibited, sentence) and not re.search(
                        r"不能|不应|不要|勿|不代表|尚未|无法|不等于|不得", sentence
                    ):
                        raise ValueError("model_unsupported_claim_invalid")
                result.update(
                    mode=self.model.mode,
                    reason=None,
                    message=parsed.message,
                    decision=parsed.model_dump(),
                    provider=self.model.name,
                    model=self.model.model,
                    model_response={**metadata, "schema": "followup.v1", "protocol": "validated"},
                )
            except (
                ApprovalError,
                httpx.HTTPError,
                TimeoutError,
                ValidationError,
                ValueError,
                ModelResponseError,
            ) as exc:
                result["reason"] = "explanation_unavailable_or_invalid"
                result["error_type"] = type(exc).__name__
                result["rejection"] = rejection
                if metadata:
                    result["model_response"] = {
                        **metadata,
                        "schema": "followup.v1",
                        "protocol": "rejected",
                    }
            finally:
                result["usage"] = dict(
                    model_calls=1,
                    reserved_usd=str(amount),
                    input_tokens=reply.input_tokens if reply else None,
                    output_tokens=reply.output_tokens if reply else None,
                    estimated_usd=str(self.model.cost(reply))
                    if reply and self.model.paid
                    else None,
                )
        # Paid responses never publish after permission, privacy or business changes.
        try:
            _, current_version, _ = await self.followup.facts(subject, sid, kind, rid)
        except ApprovalError:
            if trace_scope:
                trace_scope.decision(
                    "discarded", schema="followup.v1", fallback_reason="authorization_changed"
                )
            raise
        if current_version != version:
            if trace_scope:
                trace_scope.decision(
                    "discarded", schema="followup.v1", fallback_reason="fact_version_changed"
                )
            raise ApprovalError(409, "assistant_followup_explanation_stale")
        async with self.c.approvals.connection() as conn, conn.transaction():
            await self.c.row(conn, subject, sid, lock=True)
            await conn.execute(
                "UPDATE assistant_followup_explanations SET status=%s,payload=%s "
                "WHERE session_id=%s AND explanation_key=%s",
                (
                    "completed" if result["mode"] == "model" else "unavailable",
                    self.c.seal(subject, sid, result),
                    sid,
                    key,
                ),
            )
        accepted = result["reason"] is None and "decision" in result
        model_trace.decision(
            "model" if accepted and result["mode"] == "model" else "fallback",
            touchpoint="followup_explain",
            scope=trace_scope,
            schema="followup.v1",
            protocol=(result.get("model_response") or {}).get("protocol"),
            selected_branch="explanation" if accepted else "unavailable",
            fallback_reason=result.get("rejection") or result["reason"],
        )
        return result
