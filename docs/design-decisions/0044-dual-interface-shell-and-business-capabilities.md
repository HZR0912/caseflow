# ADR 0044：D1 同身份双界面与具体业务能力

日期：2026-11-05。范围：D1；承接 ADR0043，不代表持久会话或 Agent 已实现。验证结果见本轮 `docs/d1-verification-2026-11-05.md`。

## 入口、身份与恢复

保留 `/approvals` 静态入口和 `/traces`、`/eval`、`/approval-assets` 的原实现。新增 hash 规范路由 `/assistant`、`/assistant/{id}`、`/workspace/{module}`、`/workspace/requests/{id}`、`/workspace/personnel/{id}`。旧 home、requests、reviews、attention、new、settings、help、ready、assets、personnel、procurement 以及 request/{id} 都可解析；规范化以 replaceState 完成，不增加历史项，不写业务。

无 hash 的首次登录读取服务端 recommended_view；显式深链优先。最近界面只在 `caseflow:view:v1:{encoded tenant}:{encoded subject}` 保存 assistant/workspace 两种枚举。token 仍仅在内存；刷新重登后按深链重读。退出与身份失效清除对象路由，另一身份不会继承上一身份的申请。原 P7 sessionStorage 幂等恢复引用仍按其原租户/用户键保存，不改变算法或恢复口径。

切换不写认证信息。页面导航、pageshow 和从隐藏页返回时递增请求代次、卸载旧模块、清除视图缓存，重读 identity/capabilities/list/object；过期响应丢弃。模块读权变化时更新能力并重挂相应子模块。401/subject_inactive 清空身份；对象 403 清空对应对象，其他工作台入口仍可用。原未提交表单不是 D2 会话，跨页会清除；不承诺自动恢复未实现的助手上下文。

## 能力 API v2

`GET /v1/workspace/capabilities` 保留全部旧字段，增加 schema_version=2、recommended_view、businesses、views。TS/JSON schema 从 Pydantic 响应模型生成，不在浏览器根据角色自授能力。

四业务值为 `{can_start, can_read_candidates, scope, reason_code}`。scope 是入口候选范围提示，不是具体对象授权；can_start 不表示目标人员、报价或执行已获批准。

| 业务 | 实际共享判定 | 边界 |
|---|---|---|
| onboarding | `onboarding_p5.candidate_scope` 供目录及能力共同调用；创建结合原 approval.create 与 `_can_request_for` | 假主管角色没有实际 is_lead 仍拒绝目录；personnel.read 不代替此资格 |
| procurement | 原 approval.create；`procurement.intake.candidate_scope` 与 `/people` 共用 | 候选仅当前本人/原主管HR范围，范围仍由原查询和提交校验；未改变采购角色规则 |
| offboarding | 原 `personnel.permit(..., personnel.request)` | 当前没有通用候选目录，can_read_candidates=false，明确标注而非冒用入职目录 |
| role_change | 同一 P6 permit；继续保留目标部门/双部门/临时权限后续检查 | can_start 不是 HR 确认或执行资格 |

views 同时开放两界面；workspace_scope 为 self/authorized；duty 为 employee/manager/hr/finance/security/operations。员工可读本人 Trace 不算运营职责。主管推荐需要真实组织主管关系。财务职责优先于兼任主管标签；财务首页展示职责入口，只有用户进入采购模块后才加载该模块授权数据。

能力读取失败时新业务入口关闭，不回退到通用 can_create。旧 API 客户端仍能读取旧字段；部署新页面须同步部署 v2 能力接口。新页面连接旧接口会安全关闭业务入口，不伪造兼容能力。

## UI 和后续阶段

助手提供最近办理、对话、活动、当前方案四个区域，输入和确认明确未就绪；只有原业务入口可使用。进入两界面不自动创建会话、调用模型、预演或提交。入职旧对话/表单仅在已授权的 `new` 页面实际挂载，修复隐藏组件仍请求目录的根因。

统一容器最大1280px，正文15px，新增卡片桌面24px/移动16px，移动端单列与可展开方案。D7 再完成统一业务详情和财务模块拆分，本阶段不改历史申请投影。

无数据库迁移、无策略变更；当前实查 head 为 `0031_workspace_corrections`。D2 仍需在当时 head 上新增迁移，按 ADR0043 复用 memory_sessions 并完成同连接确认消费/原提交/审计事务。本阶段没有引入第二个会话事实源。
