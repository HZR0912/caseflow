# 0035：独立采购的可信报价、冻结阈值与追加式账务

> 2026-11-01 更正：本文保留为历史决策记录。原文关于“在途收紧不补审批”的取舍与原定 P7 验收冲突，已被 ADR 0036 替代；报价、重新报价、交付和 P5 接入须以本次代码与实际验证为准。2026-10-31 的范围及历史验证不代表原 P7 已完成，不得用于豁免验收。

- 状态：已接受（P7 后端纵向闭环）
- 日期：2026-10-31
- 影响范围：MockCorp Money、`core/procurement`、`core/graph/{approval_service,stages}`、`policies/authz.rego`、`apps/api/procurement.py`、迁移 0026

## 背景

P7 之前，资金动作只有入职内嵌席位采购：单价由申请人在 `OnboardingFacts.unit_price_cents` 里给出，计划直接把它写进 `money.create_order` 参数；P5 之后这条路径被 `p7_procurement_required_for_paid_onboarding` 整体阻断。阈值 500000 分写死在 `policies/authz.rego` 与 `core/memory/organization.py` 的默认参数里，没有版本、生效时间和修改人；余额是一个可被整体覆盖的标量 `mockcorp_state.state->'balance_cents'`，没有期初分录，也没有可对账的流水。

这三件事都不能靠“把默认值改成别的常量”解决：价格必须来自供应方，阈值必须可追溯且不能追溯影响已提交的申请，余额必须能逐笔核对。

## 决策

### 1. 报价由 MockCorp 签发，价格不进请求体

新增 `POST /v1/money/quotes`，入参只有 `item_id` 与 `quantity`。MockCorp 从自己的目录表 `money_catalog` 读取单价，返回：

```
{ quote: <opaque token>, item_id, vendor, currency, quantity,
  unit_price_cents, total_cents, catalog_version, available_seats, valid_until }
```

`quote` 是 HMAC-SHA256 签名的令牌，载荷含 tenant、item、数量、单价、目录版本、失效时间。签名密钥复用 `MOCKCORP_PROVIDER_GRANT_SECRET`（已有基础设施，不新增密钥分发面）。

`money.create_order` 扩展为可选 `quote` 字段。**带 `quote` 时单价以令牌为准**：供应方重算签名、核对租户、目录版本、有效期、item、数量与总额；请求体里的 `unit_price_cents` 必须与令牌一致，不一致即 `quote_binding_mismatch`。不带 `quote` 的历史计划保留原行为（旧申请仍可执行），但 P7 规划器永远生成带 `quote` 的计划。

CaseFlow 侧申请人只能拿到“报价结果”，看不到也改不了 `unit_price_cents` 的生成逻辑；服务端在提交时取一次报价、把令牌和单价写入冻结计划，执行时由供应方二次核验。报价过期（`valid_until`）或目录版本变化（改价）时供应方拒绝下单，申请转入需要重新报价/重新审批的显式状态，而不是照旧下单。

### 2. 阈值是版本化配置，且冻结在申请里

新增表 `procurement_policy_versions(tenant, version, threshold_cents, effective_from, created_by, reason, created_at)`，主键 `(tenant, version)`。无记录时视作隐式 v1：`threshold_cents=500000`、`policy_version="procurement-threshold@1"`。

只有具备 `finance.policy.manage` 能力、并且 OPA 对 `finance.policy.manage` 动作放行的人能追加新版本；版本只追加不修改，生效时间不早于当前时间。

**提交时冻结**：规划阶段读取当前生效阈值，把它和策略版本写进 `snapshot["procurement"]`，审批路由、OPA 上下文、审批卡展示全部使用这个冻结值。之后改阈值只影响新提交的申请。

代价与边界（见“代价”）：已提交未审批的申请不会因为阈值上调而“自动降级”，也不会因为阈值下调而“自动升级”。我们选择的是可解释、可复现优先；跨申请的规则重评估被明确列为未实现项。

### 3. 账务是追加式分录，余额是分录的结果

新增表 `mockcorp_ledger(tenant, id bigserial, entry_type, order_id, operation, amount_cents, balance_after_cents, idempotency_key, created_at)`，`entry_type ∈ {opening, purchase, refund}`。行只追加，不改不删。

每次资金变更在**同一个 MockCorp 事务**里同时写：业务状态、幂等收据、操作日志、账务分录。`balance_after_cents` 必须等于本事务提交后的 `state.balance_cents`，由供应方代码断言，并由对账端点复核 `sum(amount_cents) == balance_cents`。

首次写入前补一条 `opening` 分录，金额等于初始余额——迁移出来的历史余额因此有一个明确的期初来源，不伪造不存在的历史交易。

退款沿用既有 `money.refund` 幂等路径，额外写一条 `refund` 分录，用增量而不是快照覆盖余额。“解绑席位”不等于“退款”，两者在流水里是不同的分录/操作。

### 4. 审批路由复用 P2 关口，不新建并行审批体系

采购申请走 `business_type="procurement"`，计划只含 `money.*` 步骤。

- `total_cents < threshold_cents`：单关口 `procurement`，需要 `team_lead.approve`，候选范围为申请所属部门的在职主管，排除申请人本人。
- `total_cents >= threshold_cents`：先关口 `procurement`（主管确认业务必要性），再关口 `finance`（需要 `finance` 职责、`procurement.approve_high_amount` 能力、额度覆盖整单）。第二关不复制第一关的批准，同一人不能跨关口重复签字。

恰好等于阈值走高额分支。没有合格审批人时进入 `pending_assignment`，不降级给 `security_admin`、`hr` 或技术 `admin`。

### 5. 读取分离

`GET /v1/procurement/catalog` 与 `POST /v1/procurement/quote`：任何在职业务角色可读，服务端以受限供应方身份代取，只返回该请求相关的报价事实。

`GET /v1/procurement/account`、`GET /v1/procurement/ledger`：需要 `finance` 职责与 `inventory.finance` 能力，且按租户隔离；员工看不到公司总余额与流水。

## 被否掉的选项

- **价格放在请求体、由后端“校验”**：无法证明校验逻辑与目录一致，也无法阻止改价后照旧执行。
- **把阈值写进环境变量**：改一次要重启，且没有修改人/原因，历史申请无法解释当时按什么规则路由。
- **阈值变更时扫描在途申请并重新挂起**：会引入跨申请的规则重评估、二次确认和“变宽松时不跳关”的记录负担；本轮明确不做，并把该边界写进报告。
- **余额按快照覆盖**：无法对账，也无法回答“这 300 万是从哪几笔来的”。
- **给采购造一套独立的审批表**：与 P2 关口、P4 恢复、P6 到期台账全部重复，且会让职责分离规则出现第二处实现。

## 代价

- 报价令牌引入了一个新的“过期”维度：申请可能在审批期间因报价过期而无法执行，需要显式的“重新报价并重新审批”入口。本轮只实现拒绝与状态标记，重新报价的自动续签留到下一阶段。
- 冻结阈值意味着“提交时点的规则”优先于“执行时点的规则”。当阈值被下调时，一份已按低额路由的申请仍按低额审批；这是已知的、被明确接受的宽松点。
- `mockcorp_ledger` 与 `state.balance_cents` 是同一事实的两种表达，必须靠代码断言与测试维持一致；我们接受这个冗余，因为它让对账可以在不解析业务状态的前提下完成。
- 旧计划（无 `quote` 字段）仍可执行，意味着“价格必须来自供应方”这条规则对历史数据不是强制的。这是兼容性取舍，不是新流程的允许路径。

## 复核点

1. 若未来需要“阈值变更影响在途申请”，必须先实现跨申请重评估与二次确认，并写新 ADR，不能在现有代码里顺手加。
2. 若接入真实供应商，报价令牌应由供应商签发并带其签名体系；本轮的 HMAC 是 MockCorp 内部等价物，不能宣称已对接真实价目系统。
3. 当 `mockcorp_ledger` 行数增长到需要分区时，`balance_after_cents` 的一致性检查需改为增量校验。
