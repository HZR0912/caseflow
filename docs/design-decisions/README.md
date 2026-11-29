# 架构决策记录（ADR）

每个关键取舍一页：背景、选项、决定、代价。面试时可以直接翻给对方看。

| 编号 | 决策 | 状态 |
|---|---|---|
| [0001](0001-opa-vs-dsl.md) | 策略引擎选 OPA + Rego，而非自研 DSL / Python if | 已接受 |
| [0002](0002-trusted-api-identity.md) | 用服务端 token 映射建立最小可信身份来源 | 已接受 |
| [0003](0003-mockcorp-transactions.md) | MockCorp 原子幂等、预演和故障语义 | 已接受 |
| [0004](0004-mockcorp-oplog.md) | MockCorp 独立操作日志，失败路径也写 | 已接受 |
| [0005](0005-policy-rag.md) | 制度知识库：按条款切块、版本是块的属性、引用必须可验证 | 已接受 |
| [0006](0006-input-guardrails.md) | 输入护栏：规则先行、归一化只用于匹配、越权只打标签不拦 | 已接受 |
| [0007](0007-understand-plan-preview.md) | 入职规划、DAG 与事务预演 | 已接受 |
| [0008](0008-durable-approval.md) | 持久审批与崩溃窗口恢复 | 已接受 |
| [0009](0009-durable-execution.md) | 加密参数、审批绑定与持久执行日志 | 已接受 |
| [0010](0010-scoped-saga.md) | 冻结分组、收据绑定补偿与部分成功 | 已接受 |
| [0011](0011-scoped-memory.md) | 显式分层记忆、加密会话与关系型组织目录 | 已接受 |
| [0012](0012-observability.md) | 显式 OTel、独立持久回放与可选 Langfuse | 已接受 |
| [0013](0013-evaluation-gate.md) | 真实收据评测、五次全通过与显式版本基线 | 已接受 |
| [0014](0014-bounded-database-pools.md) | 有界数据库连接池、显式解锁与并发回归 | 已接受 |
| [0015](0015-background-and-reconciliation.md) | 持久执行授权、后台接续与收据对账结案 | 已接受 |
| [0017](0017-task-oriented-workspace.md) | 面向员工和主管的办事工作台、分步申请与角色待办 | 已接受 |
| [0018](0018-audit-chain.md) | 链式审计落在新增 `audit_events`，只记审批生命周期关键转移 | 已接受 |
| [0019](0019-audit-atomicity-and-binding.md) | 审计追加单事务、事务级链头锁，哈希绑定 tenant/request_id | 已接受 |
| [0020](0020-role-scope-and-three-layer-authz.md) | 六类业务角色、组织范围过滤、OPA 三层授权与受限服务执行契约 | 已接受 |
| [0021](0021-p0-p1-authorization-closure.md) | 同关口重放、整单职责与持久受限执行授权闭环 | 已接受 |
| [0022](0022-readonly-preview-authorization.md) | 独立只读预演授权、目标投影与按权限延期核验 | 已接受 |
| [0023](0023-stage-gates-and-auto-continuation.md) | 版本化双关口、限定自动办理、业务事件与 P3 阶段授权契约 | 已接受（P2 最小范围） |
| [0024](0024-scoped-asset-inventory.md) | 显式账号映射、独立只读授权、有界分页盘点与保守完整性 | 已接受（P3-A 本地验收） |
| [0025](0025-mcp-stage-asset-tools.md) | 真实 MCP、阶段资源条件绑定、原子资产工具与受控恢复 | 已接受（P3-B 本地 MockCorp 范围） |
| [0026](0026-receipt-bound-restoration-and-causal-scope.md) | 恢复真实对象绑定、Owner 登记边界与收据证明的申请内变化 | 已接受，实测见 P3 增量修复报告 |
| [0027](0027-restoration-current-resource-scope.md) | 恢复的当前资源范围校验与资源关系版本绑定（旧收据不授予当前写权） | 已接受，见 P4 准入资源范围验证报告 |

| [0028](0028-parent-instance-evidence.md) | 原成功收据的父实例代次、当前版本与阶段执行事务边界 | 已接受，验收见 P3 剩余验收报告 |

| [0029](0029-p5-onboarding-business-contract.md) | HR/岗位模板绑定的入职、分层审批、生效时间与收据限定回滚 | 已接受，P5 验收范围见本轮报告 |

| [0030](0030-p6-personnel-intake-and-expiry.md) | 人员变动入口、服务盘点委托、交接确认与版本化到期调度 | 已接受，P6 最终验收见 2026-10-31 报告 |

| [0031](0031-personnel-reconfirmation-and-projection.md) | 人员重新确认的不可变 case、接收版本与可恢复事务投影 | 已接受，跨范围扩展见 ADR 0034 |

| [0032](0032-role-only-personnel-confirmation.md) | 无外部效果的同范围岗位变动、HR 模式一致性与独立确认 | 已接受，P6 最终验收见 2026-10-31 报告 |

| [0033](0033-p6-cross-department-role-confirmation.md) | 跨部门岗位确认与人员事实投影边界 | 已接受，执行范围限制由 ADR 0034 扩展 |

| [0034](0034-p6-dual-scope-role-execution.md) | 双侧转岗范围、最小撤旧增新、事实切换、收据恢复与停止后的重新办理 | 已接受，本地验收与 P7 准入见 2026-10-31 P6 报告 |
| [0035](0035-procurement-quote-frozen-threshold-ledger.md) | 独立采购可信报价、冻结阈值与追加式账务 | 已接受，P7 集成回归仍有执行授权绑定阻塞 |
| [0037](0037-p7-atomic-revisions-and-business-replay.md) | P7 修订原子提交、业务键与退款重放 | 已接受，本地 MockCorp 复验见 P7 报告 |
| [0038](0038-p7-stable-initial-replay.md) | P7 初次采购的稳定确认重放摘要与历史兼容 | 已接受，验收见 P7 初次重放报告 |

## 写 ADR 的规矩

1. **必须写代价**：只写优点的 ADR 是宣传稿，不是决策记录。
2. **必须写被否掉的选项**：否则读者无法判断你是否真的做过选择。
3. **决定之后要有复核点**：如果前提变了（比如 Rego 规则长到读不懂），要能指出在哪里重新评估。
# P7 修复契约补充

- [0036：批准链、当前规则与收据限定的采购交付](0036-p7-approval-chain-and-delivery.md)，替代 0035 中与原规格冲突的在途规则取舍。
| [0039](0039-workspace-capabilities-and-business-entries.md) | 工作台能力视图与四类业务入口；原退回=拒绝决定已更正 | 部分决定由0040替代，保留历史 |
| [0040](0040-p8-scoped-actions-and-corrections.md) | 对象动作、原键恢复、持久补正、带原因取消与账务对账兼容 | 实现及验收范围见本轮报告，尚非P8完成证明 |
| [0041](0041-p8-paid-onboarding-continuation.md) | 组合入职采购来源、剩余金额与受控交接名称 | 增量实现，验收见 P8 最终组合报告 |
| [0042](0042-p9-acceptance-evidence.md) | P9 分轨验收、隔离复现与白名单证据 | 本轮验证进行中，不代替验收结果 |
| [0047](0047-procurement-assistant-original-p7-boundaries.md) | D4 采购候选、真实预演、混合分配及原 P7 后继 | 真实模型验收未关闭，见 D4 报告 |
| [0048](0048-onboarding-assistant-original-p5-and-batches.md) | D5 可信 HR 修改、单人入职与整单采购批次 | 实际验收及模型边界见 D5 报告 |
| [0050](0050-personnel-assistant-evidence-and-temporary-grants.md) | D6 可信人员盘点建议、原审批和独立临时授权 | 实际验收、费用和协议边界见 D6 报告 |

## D10 阶段索引

D0—D9 的原始报告、模型结果、预算和失败证据保持不变。D9 最终冻结结果见 `../d9-final-verification-2026-11-10.md`、`../d9-final-model-results-2026-11-10.json`、`../d9-final-acceptance-matrix-2026-11-10.md` 和 `../d9-final-evidence-index-2026-11-10.json`。

D10 只整理演示和复核交付，不扩展业务阶段：

- [D10 验收报告](../d10-acceptance-report-2026-11-10.md)
- [D10 演示操作单](../d10-demo-runbook-2026-11-10.md)
- [D10 AG01—AG18 矩阵](../d10-ag-matrix-2026-11-10.md)
- [D10 契约复核](../d10-contract-audit-2026-11-10.md)

MockCorp、ASGI、HTTP、MCP stdio 和真实 SaaS 的边界以 D10 契约复核为准；历史 503、审批锁竞争、全仓静态问题和模型样本限制继续作为风险记录。
