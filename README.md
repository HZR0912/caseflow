# CaseFlow（事务官）

[![CI](https://github.com/HZR0912/caseflow/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/HZR0912/caseflow/actions/workflows/ci.yml)

CaseFlow 是一个面向企业跨系统办事的 Agent 与审批工作台，覆盖软件席位采购、员工入职、离职与转岗。主链路坚持确定性约束与人工把关：对话解析需求 -> 核验制度、目录与库存 -> 预演冻结草稿 -> 按角色分派审批 -> 幂等执行与失败补偿 -> 链式审计与售后跟进。

## 当前进度

| 模块 | 状态 | 已落地能力 |
|---|---|---|
| **软件采购助手 V2** | 已完成本阶段封口 | 多商品自然语言解析、先买后分配、可复用许可与预算查验、圆角悬浮输入卡片与「快速 / 深度思考」请求级切换、员工/主管/上级主管/财务分级审批、提交后进度解释、席位换绑与停用退款 |
| **入职 / 离职 / 转岗** | 基础层已就绪（下一阶段深化） | P5 入职双关口与岗位模板、P6 人员变动与权限到期调度、D5/D6 助手基础会话与工作台入口已接入；下一阶段重点完善自然语言交互与全流程闭环 |
| **平台底座（W1–W12 / P0–P9）** | 已建成 | OPA 三层权限与职责分离、PostgreSQL 持久化审批与强杀断点恢复、加密执行计划与 Saga 逆序补偿、后台 worker 自动接续、制度 RAG（版本冲突解析与原文偏移校验）、输入护栏、只读评测看板 `/eval` 与追踪回放 `/traces` |

采购助手 V2 在对话侧默认使用低延迟「快速」模式，面对多约束采购、模糊售后意图或条件查证时可按需切换「深度思考」模式（放宽受支持模型的输出上限至 2048 tokens，默认快速模式与历史幂等哈希保持兼容）。对话回复与规则判断不绕过服务端校验、预算上限或 OPA 授权，模型不可用时自动退回受限或规则路径。

## 快速开始

环境要求：Python 3.12、`uv`（或已安装依赖的 `.venv`）、Node.js 22、Docker（提供 PostgreSQL / pgvector、Redis、OPA）。

### 1. 多人采购助手一键演示（推荐）

在仓库根目录启动隔离公司演示环境（使用 MockCorp 与合成组织数据，不触碰真实企业账号或资金）：

```powershell
.\.venv\Scripts\python.exe -m scripts.procurement_chat_demo start --company
```

启动完成后会打印本地访问地址与会话 ID，并在本机生成 `tmp/procurement-chat-demo/company-logins.md`（不随仓库分发），列出员工、HR、部门主管、上级主管与共享财务等 10 个演示账号及访问码。测试结束后按返回的 `<session_id>` 清理本次独立数据库与进程：

```powershell
.\.venv\Scripts\python.exe -m scripts.procurement_chat_demo stop <session_id>
```

多人分角色验收步骤见 [采购职责与真人验收流程](docs/procurement-role-handoff-acceptance.md)。

### 2. Docker Compose 完整服务启动

首次启动前初始化 `.env` 与六类业务角色演示凭据（脚本以 UTF-8 无 BOM 写回，`.env` 里只存访问码 SHA-256，原始访问码仅打印一次）：

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
uv sync --frozen --extra dev
uv run python -m scripts.setup_demo_credentials
docker compose --profile app up -d --build
uv run alembic upgrade head
```

服务就绪后可访问 `http://127.0.0.1:8000/approvals`（办事助手与审批台）、`/eval`（评测看板）、`/traces`（追踪回放）与 `/healthz`（健康检查）。修改 `policies/*.rego` 后需执行 `docker compose restart opa` 使策略生效。本机热重载可停掉容器内 API/worker，仅保留基础依赖：

```powershell
docker compose --profile app stop api worker
docker compose up -d
uv run uvicorn apps.api.main:app --reload --port 8000
```

### 3. 常用验证命令

```powershell
# 代码格式与静态检查
uv run ruff format --check .
uv run ruff check .

# 离线后端单元测试与策略单测（无需数据库）
uv run pytest -m "not integration" -q
opa fmt --diff --fail policies tests/policies
opa test policies tests/policies -v

# 制度检索与输入护栏离线评测（CI 同款门禁）
uv run python -m eval.run_rag_eval
uv run python -m eval.run_guardrails_eval

# 前端单测与生产构建
npm --prefix apps/web test -- --run
npm --prefix apps/web run build

# 隔离 PostgreSQL 集成回归（自动建临时库、跑迁移并在结束后销毁）
uv run python -m scripts.verify_integration tests/test_assistant_thinking_mode_integration.py -q
# 全量集成回归需显式开启
uv run python -m scripts.verify_integration --all-integration -m integration -q
```

## 仓库结构

```text
apps/
  api/               FastAPI 主服务、鉴权、助手与业务接口
  mockcorp/          Mock 企业系统（HTTP / MCP stdio、持久化幂等、故障注入与账务流水）
  web/               Vue 3 + TypeScript 办事助手、审批工作台、/eval 与 /traces 前端
core/
  assistant/         对话路由、采购语义解析、售后分流、思考模式、草稿版本与查证编排
  procurement/       席位采购、配额与容量校验、修订、改绑与退席退款业务域
  access_lifecycle/  人员生命周期（入职/离职/转岗）核心契约与执行保护
  assets/            外部账号映射、资产盘点与受限恢复原语
  graph/             LangGraph 状态机、审批中断/恢复、条件查证只读子图
  guardrails/        输入归一化、注入检测、PII 请求级脱敏与缺槽追问
  rag/               制度切块、上下文前缀、BM25 + pgvector RRF 融合与版本冲突解析
  tools/             加密执行计划、幂等重试网关、Saga 补偿与阶段授权
  jobs/              持久执行授权与后台 worker 接续
  memory/            会话恢复、个人偏好与组织归属记忆
  policy/            OPA 客户端与策略查询封装
  obs/               OpenTelemetry / Langfuse 追踪与成本计量
policies/            OPA Rego 授权策略与单测
migrations/          Alembic 数据库迁移脚本（0001–0043）
data/                现行与历史制度语料、护栏评测集
eval/                场景评测 runner、门禁规则、基线与代表性评测摘要
scripts/             隔离演示启动器、集成验证入口与端到端验收脚本
tests/               后端离线单测与隔离库集成测试
docs/                架构说明、契约文档、ADR 与阶段验收报告
```

## 边界与已知限制

- 当前演示环境默认连接本地 MockCorp 与合成组织目录，未接入真实企业 SSO、支付通道或第三方商业 SaaS。
- 演示凭据为静态 SHA-256 映射（支持通过 `org_members.active = false` 即时停用账号），生产级身份联邦未实现。
- 输入护栏采用规则检测，语义级改写仍存在漏检可能；所有越权拦截以服务端与 OPA 策略为准。
- 执行器需要稳定的 `EXECUTION_ENCRYPTION_KEY`，缺少供应方回执的未知执行结果保留人工对账结案路径。

## 关键文档索引

- 架构与设计决策：[系统架构](docs/architecture.md) · `docs/design-decisions/`（ADR 目录）
- 采购助手与工作台：[采购职责与真人验收流程](docs/procurement-role-handoff-acceptance.md) · [采购 V2 阶段收口](docs/procurement-v2-phase2-closure-2026-12-05.md) · [助手人工验收说明](docs/ux-human-assistant-acceptance.md) · [P7 采购办理说明](docs/p7-procurement-usage.md)
- 入职与人员变动：[P5 入职契约](docs/p5-onboarding-contract.md) · [P6 人员变动契约](docs/p6-personnel-contract.md) · [工作台使用说明](docs/workspace-usage.md)
- 运行、恢复与评测：[P9 隔离交付说明](docs/p9-delivery-usage.md) · [D10 验收报告](docs/d10-acceptance-report-2026-11-10.md) · [后台恢复说明](docs/background-recovery.md) · [W10 可观测性](docs/w10-observability.md) · [W11 评测与门禁](docs/w11-evaluation.md)
