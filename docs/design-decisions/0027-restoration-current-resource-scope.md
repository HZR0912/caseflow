# ADR-0027：恢复的“当前资源范围”校验与资源关系版本绑定

日期：2026-10-29。状态：接受。验收以本轮增量修复报告
`docs/p4-admission-resource-scope-verification-2026-10-29.md` 为准。

> ADR-0028 补充历史实例证据及真实签发检查。本文中的 `validate_stage_call` 指供应方接收预检，不能等同于 `stages.decide` 签发；当时当前 revision 绑定只证明恢复准备后的变化。

## 背景

ADR-0026 让恢复绑定“恢复到哪个账号、哪个人”，但只证明**过去**发生过什么。
`restore_asset` 分支允许被撤销成员不出现在当前盘点中（改用成功收据校验），却没有
校验该成员所属**上级资源**（成员→仓库、工单→项目、绑定→许可/订单）当前是否仍在
申请人/审批人的授权范围内。实测可复现：front 仓库转到 back 后，front 的两关审批人
仍能用旧撤权收据把成员恢复进 back 仓库，并产生正式 `code.restore_asset` 收据。

旧成功收据证明过去的效果，不授予对该资源**当前**的操作权。账号绑定解决了“恢复给谁”，
还必须解决“恢复到哪个资源、该资源现在归谁、当前关口是否有权处理”。

## 决定

1. **从可信效果解析上级资源**：不再以客户端 `resource_id`/`source_account_id` 为准，
   而是从成功收据的实际 `changes` 推导全部受影响的上级资源：
   Code 成员→`repos`（`repo_id`）、Code Owner 变更→`repos` 本身；
   Ticket 工单→`projects`（`project_id`）；Money 绑定→`orders`（`order_id`）；
   Identity 账号/邮箱→对应 `users` 身份。
2. **三处同一契约**：`core.assets.evidence.current_parent_bindings()` 在
   (a) 计划准备 `prepare_asset`、(b) 阶段供应方校验 `validate_stage_call`（其内部调用
   `restoration_source`）、(c) 供应方原子执行 `asset_operations.restore()` 三处执行。
   每个上级资源必须是：存在于本租户当前状态、当前归属部门等于快照/恢复目标部门、
   且（在准备与原子执行处）包含在 `scope.systems[system].resource_ids` 内。
   缺失、未分类、归属冲突或超范围一律拒绝。
3. **区分“删除”与“转范围”**：被删除的成员/工单/绑定**无需**出现在当前盘点（继续依
   成功收据恢复）；但其**上级资源**必须存在且仍在范围内。上级资源已删除/重建/转移时
   拒绝或要求重新审批，不能把“被删成员可依收据恢复”误放宽为“上级资源也可任意”。
4. **资源关系版本绑定**：`restoration_source()` 输出 `resource_scope`，
   每项含 `system/collection/resource_id/department_id/revision/deleted` 及其摘要，
   并入 `restoration_digest()` 与阶段契约的 `ResourceVersionBinding.state_digest`。
   资源版本来自 `mockcorp_resource_versions`（触发器在删除/重建/变更时递增 version 并
   维护 deleted）。准备→阶段→执行任一环节版本/部门变化都会使摘要不符而拒绝。
   **例外**：Identity 的上级资源就是被软封禁的对象本身，其内容版本已由
   `object_bindings` + `after_revision` 绑定；因此 identity 的 `resource_scope` 只绑定
   存在性、部门与归属，不重复绑定该版本，否则会在阶段层掩盖供应方本应给出的
   ABA 冲突（`asset_restore_external_change`）。
5. **锁序消除竞争**：范围核对以 `SELECT ... FOR SHARE` 锁住 `org_systems`（code/ticket）
   与 `mockcorp_asset_metadata`（money），与 `OrganizationService.put` 的整表 DELETE/
   INSERT 及元数据更新形成明确先后：迁移先提交则恢复读到新范围并拒绝；恢复先提交则
   迁移随后正常进行，不误报恢复越权。上报在普通查询中不生效，故仅在供应方写事务内
   提供真正互斥。

## 兼容性

- 历史 `object_bindings IS NULL` 的效果不回填；仍经 `legacy_bindings()` 无歧义重建，
  否则 `asset_restore_legacy_binding_unavailable` 要求人工核对。
- 已冻结计划的阶段摘要：`validate_stage_call` 接受三种摘要——
  本轮完整摘要（含 `resource_scope`）、ADR-0026 的九字段摘要、ADR-0026 前的四字段
  兼容摘要。**摘要兼容不豁免当前范围**：`restoration_source()` 无论如何都会重新执行
  当前上级资源校验，越界/迁移/缺失即拒绝。
- 不新增数据库列、不改写历史收据、摘要、计划或审计链；`resource_scope` 仅作为
  运行时证据与摘要输入。

## 代价与替代方案

恢复需要额外读取上级资源与版本，且合法恢复依赖上级资源稳定存在。替代方案（删除
scope 检查、全禁恢复、把登记权当过户权）分别扩大授权、破坏正常恢复或保留旁路，均不采纳。

## 复核点

新增恢复动作或资源关系（例如工单→多项目、许可→费用单）前，必须扩展
`affected_parents()` 的白名单并在报告覆盖矩阵中登记；不能让未登记集合默认放行。
范围核对接口（`/v1/assets/operations/{id}/effects`）继续按当前系统可见性授权读取，
允许申请人查看自己历史效果，但读取本身不授予写权限。
