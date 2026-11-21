"""Durable W6 graph: inputs are frozen, redacted W5 results, never raw requests."""

from itertools import pairwise
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import Field, model_serializer, model_validator

from core.graph.contracts import StrictModel
from core.obs.runtime import node


class ApprovalDecision(StrictModel):
    decision: Literal["approve", "reject"]
    reason: str = Field(default="", max_length=1000)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f-]{27}$")
    gate_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,49}$")

    @model_validator(mode="after")
    def rejection_reason(self):
        self.reason = self.reason.strip()
        if self.decision == "reject" and not self.reason:
            raise ValueError("rejection_reason_required")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if self.gate_id is None:
            result.pop("gate_id", None)
        return result


class ApprovalState(TypedDict, total=False):
    request_id: str
    snapshot: dict
    plan_hash: str
    status: str
    trace: list[str]
    approval: dict
    report: str


def build_approval_graph(checkpointer):
    def review(state):
        return {"status": "awaiting_approval", "trace": ["review"]}

    def approval(state):
        # This node restarts on resume. No IO or other side effects before interrupt.
        choice = interrupt({"request_id": state["request_id"], "plan_hash": state["plan_hash"]})
        if choice.get("plan_hash") != state["plan_hash"]:
            raise ValueError("approval_plan_mismatch")
        if choice.get("decision") not in {"approve", "reject"}:
            raise ValueError("invalid_approval_decision")
        return {"approval": choice, "trace": [*state["trace"], "approval:" + choice["decision"]]}

    def report(state):
        approved = state["approval"]["decision"] == "approve"
        return {
            "status": "approved_ready" if approved else "rejected",
            "report": "审批通过；审批本身未修改业务数据，实际进度请查看执行记录。"
            if approved
            else "申请已拒绝，未执行。",
            "trace": [*state["trace"], "report"],
        }

    graph = StateGraph(ApprovalState)
    graph.add_node("review", node("review", review))
    graph.add_node("approval", node("approval", approval))
    graph.add_node("report", node("report", report))
    graph.add_edge(START, "review")
    graph.add_edge("review", "approval")
    graph.add_edge("approval", "report")
    graph.add_edge("report", END)
    return graph.compile(checkpointer=checkpointer)


def build_stage_graph(checkpointer, gate_ids=("foundation", "access")):
    """Pure checkpoint projection of committed decisions and execution facts.

    Approval and stage-result interrupts are deliberately separate. A resumed node
    never calls a tool; only the existing persistent worker/executor performs IO.
    """

    def gate_node(gate_id):
        def wait(state):
            choice = interrupt(
                {
                    "kind": "approval",
                    "gate_id": gate_id,
                    "request_id": state["request_id"],
                    "plan_hash": state["plan_hash"],
                }
            )
            if choice.get("gate_id") != gate_id or choice.get("plan_hash") != state["plan_hash"]:
                raise ValueError("approval_gate_binding_mismatch")
            return {
                "approval": choice,
                "status": "queued" if choice["decision"] == "approve" else "rejected",
            }

        return wait

    def stage_node(gate_id):
        def wait(state):
            result = interrupt(
                {"kind": "stage_result", "gate_id": gate_id, "request_id": state["request_id"]}
            )
            if result != {"gate_id": gate_id, "status": "completed"}:
                raise ValueError("stage_result_binding_mismatch")
            return {"status": "succeeded" if gate_id == gate_ids[-1] else "awaiting_approval"}

        return wait

    graph = StateGraph(ApprovalState)
    for gate_id in gate_ids:
        graph.add_node("gate_" + gate_id, gate_node(gate_id))
        graph.add_node("stage_" + gate_id, stage_node(gate_id))
        graph.add_conditional_edges(
            "gate_" + gate_id,
            lambda s, g=gate_id: "stage_" + g if s["approval"]["decision"] == "approve" else END,
        )
    graph.add_edge(START, "gate_" + gate_ids[0])
    for previous, following in pairwise(gate_ids):
        graph.add_edge("stage_" + previous, "gate_" + following)
    graph.add_edge("stage_" + gate_ids[-1], END)
    return graph.compile(checkpointer=checkpointer)
