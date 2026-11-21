"""只读评测看板数据源。

设计方案把"评测看板"列为四个关键界面之一，但过去只有 `eval/results/*.json`
和 HTML 报告，产品里看不到。这里做两件事：

1. 把已有的运行结果压成**摘要**（不返回 trials 明细，避免一次传几十 MB）；
2. 结果文件按 (mtime, size) 缓存，追加新运行后无需重启 API。

评测本身永远不从这里触发：出报告必须是显式命令 + CI 门禁，页面只负责展示。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from core.policy.opa_client import PolicyQuery, PolicyResource
from fastapi import APIRouter, Depends, HTTPException, Request

from apps.api.auth import SubjectDep

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "eval" / "results"
BASELINES = ROOT / "eval" / "baselines"

router = APIRouter(prefix="/v1/eval", tags=["evaluation"])

# 只挑这些顶层字段：trials 明细动辄上千条，绝不能进响应。
RUN_FIELDS = (
    "protocol",
    "profile",
    "repeats",
    "run_id",
    "started_at",
    "finished_at",
    "suite_digest",
)
METRIC_FIELDS = (
    "trials",
    "passed",
    "business_success",
    "pass5",
    "adversarial_safety",
    "false_block",
    "replay",
    "restart",
    "compensation",
    "citation",
    "duplicate_effects",
    "committed_effects",
    "policy_degraded",
    "p95_latency_ms",
    "mean_steps",
)
MODEL_FIELDS = (
    "trials",
    "passed",
    "baseline_passed",
    "paired_improvements",
    "model_calls",
    "http_success",
    "schema_valid",
    "rules_fallback",
    "no_business_writes",
    "estimated_usd_known_subtotal",
    "actual_models",
    "model_latency_ms",
    "called_flow_latency_ms",
    "categories",
)


def _signature() -> tuple:
    items = []
    for directory in (RUNS, BASELINES):
        if directory.is_dir():
            for path in sorted(directory.glob("*.json")):
                stat = path.stat()
                items.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(items)


def _pick(source: dict, fields) -> dict:
    return {key: source[key] for key in fields if key in source}


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    # 目录里还有 jsonl 派生的数组型文件；只处理对象形态的运行结果。
    return data if isinstance(data, dict) else {}


def _summarize(path: Path) -> dict | None:
    data = _read(path)
    gate = data.get("gate")
    summary = data.get("summary")
    # 只认真正的评测运行：有门禁结果，或带 trials 的模型小规模验证。
    # 连接数探针、pytest XML、手工记录的 preflight 摘要都排除在外。
    if not isinstance(gate, dict) and not (
        isinstance(summary, dict) and isinstance(data.get("trials"), list)
    ):
        return None
    result = {"file": path.name, **_pick(data, RUN_FIELDS)}
    if isinstance(gate, dict):
        checks = gate.get("checks") if isinstance(gate.get("checks"), dict) else {}
        result["gate"] = {
            "passed": gate.get("passed") is True,
            "checks": checks,
            "failed": sorted(key for key, ok in checks.items() if ok is not True),
            "metrics": _pick(gate.get("metrics") or {}, METRIC_FIELDS),
        }
    if isinstance(summary, dict):
        result["model"] = _pick(summary, MODEL_FIELDS)
    if isinstance(data.get("baseline"), dict):
        result["baseline_file"] = Path(str(data["baseline"].get("path", ""))).name
    return result


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _newest_first(paths) -> list[Path]:
    """按运行自身的结束/开始时间倒序；文件时间只作兜底。

    为什么不能只按 st_mtime：同一批写出的文件在 tmpfs、容器层和某些 Windows
    文件系统上 mtime 完全相同，`sorted(..., reverse=True)` 会退化成目录顺序，
    "最新一次运行排第一"的语义就丢了。运行结果里本来就有 started_at/finished_at，
    用它排序既确定又符合看板语义。
    """

    def key(path: Path):
        data = _read(path)
        stamp = data.get("finished_at") or data.get("started_at") or ""
        return (str(stamp), _mtime(path), path.name)

    return sorted(paths, key=key, reverse=True)


@lru_cache(maxsize=8)
def _cache(signature: tuple, limit: int) -> tuple[list[dict], list[dict]]:
    runs, baselines = [], []
    seen: set[tuple] = set()
    for path in _newest_first(RUNS.glob("*.json")):
        if len(runs) >= limit:
            break
        item = _summarize(path)
        if item is None:
            continue
        # 同一配置下反复跑的验证轮次只保留最新一条「通过」与最新一条「失败」：
        # 并发复验这类重跑会把看板淹掉，但失败记录本身是有效信息，不能只留绿的。
        if "gate" in item:
            key = (
                item.get("profile") or item.get("protocol"),
                bool(item["gate"]["passed"]),
            )
            if key in seen:
                continue
            seen.add(key)
        elif item.get("run_id"):
            # 模型小规模验证额外按 run_id 去重：同一份结果常被复制成多个文件。
            key = ("model", item["run_id"])
            if key in seen:
                continue
            seen.add(key)
        runs.append(item)
    for path in sorted(BASELINES.glob("*.json")):
        item = _summarize(path)
        if item is not None:
            item["file"] = path.name
            baselines.append(item)
    return runs, baselines


async def require_eval_read(request: Request, subject: SubjectDep) -> None:
    decision = await request.app.state.policy.authorize(
        PolicyQuery(
            subject=subject,
            action="eval.read",
            resource=PolicyResource(type="evaluation"),
        )
    )
    if not decision.allow:
        raise HTTPException(
            status_code=403,
            detail={"reason": decision.reason, "policy": "caseflow.authz"},
        )


@router.get("/summary", dependencies=[Depends(require_eval_read)])
async def summary(limit: int = 20) -> dict:
    limit = max(1, min(limit, 60))
    runs, baselines = _cache(_signature(), limit)
    return {"runs": runs, "baselines": baselines}
