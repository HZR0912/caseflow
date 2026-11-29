# ADR-0023：版本化关口、限定自动办理与 P3 阶段授权

日期：2026-10-28；状态：已接受（P2 最小范围），验收见 `docs/p2-verification.md`。

## 决定与边界

1. 旧申请的 workflow_version=1，仍为整单批准后显式 execute。只有新提交且显式确认服务端预演计划摘要、auto_execute=true 的申请使用 v2。不回写历史 snapshot、哈希、checkpoint、收据或审计链。v2 最小模式仅支持现有非付费入职四种操作：账号/邮箱为基础阶段，仓库成员/验收工单为访问阶段；不支持采购、批量转派、离职接管。
   预演额外返回 purpose=workflow_confirmation_v2 的加密确认凭证（15 分钟），绑定当前主体摘要、原始请求摘要、实际执行计划摘要和脱敏计划摘要。提交必须同时携带该凭证和已确认摘要；不能仅比较脱敏占位符后把另一份人员/账号参数当作同一个计划。旧请求的可选字段在为空时不进入序列化，保持历史输入幂等哈希。
2. 新增 approval_gates，主键 request_id/gate_id。冻结契约包括 tenant、request_id、plan_version、plan_hash、stage_id、ordinal、steps（operation/arguments_digest）、required_capabilities、candidate_scope、pass_condition、expires_at、resource_bindings、quote_bindings。后两个字段 P2 为空映射，表示**未进行版本核验**；P3 必须填真实资源/报价版本并新增供应方条件更新，不能把空值当作核验成功。
3. 路由仅服务端按冻结操作生成，再以当前目录和真实 OPA 验证候选：第一关要求有实际主管身份的 team_lead；第二关要求 security_admin 职责。都需活动组织、目标部门范围，禁止本人及此前关口签字人再次批准。admin 不自动候补。无候选保持 pending_assignment，可在目录修复后重新读取/审批；不跳过关口。
4. 复用 LangGraph PostgreSQL checkpointer：两个先后审批 interrupt，阶段间另有等待持久执行结果的 interrupt。节点只消费已提交决定/阶段事实，无工具副作用。业务状态是恢复来源；checkpoint 不与业务事务天然原子。提交、每关决定、background_jobs 调度意图、审计与业务事件同事务。worker 扫描 PostgreSQL 即可修复 checkpoint 和调度，Redis 仅重建唤醒，无需审批浏览器调用 execute。
5. 状态：submitted → awaiting_approval/pending_assignment → queued → running → 下一关 awaiting_approval/pending_assignment → succeeded。reject → rejected；取消 → cancelled；期限失效 → expired；撤权/计划变化/未知结果/业务失败 → blocked。步骤成功独立持久化，终态不擦掉已发生效果，也不自动全量补偿。候选查询之后，等待状态和任务停放必须在短事务内锁行重查终态；收据/基础设施重试耗尽时，任务、申请、执行日志和阻塞事件同事务保存。手动对账/后续业务不在本最小模式中隐式授权。
6. 扩展原 ConstrainedExecutionGrant 为 purpose=constrained_execution_v2，绑定 gate_id/stage_id/plan_version/contract_digest 和该阶段步骤。首次决定时签封并保存，不重签/续期/放宽。授权来源是申请人的确认意图，批准来源是本关决定；供应方身份始终专用 system_executor。当前申请人/签字人失活、身份或范围变化、策略拒绝、过期、取消、计划变化均阻止下一写入。P2 不支持申请人停用后的离职接管，不存个人 token 作为未来回收唯一凭证。
7. 同一关口同主体、operation_id 和完整 payload 的重试返回原决定，仍查当前授权；不同 payload 返回冲突。不同关口 operation_id 不复用。稳定业务幂等键继续使用 cf7 tenant/request/plan/step/真实参数摘要，与重启、调用签名 nonce 无关。
8. 未知工具效果先通过独立、受限服务收据读取核对原 key。读取只允许本申请已持久化的未知步骤，独立 OPA 读取授权，允许在原写授权撤销/过期后确认已发生事实；绝不据此恢复写权限。确认成功后保存实际结果；无收据时只有当前写权限仍合法才可按原键尝试。取消与在途调用竞争时，最多承认已通过供应方检查的在途效果，随后核对并阻断后续步骤，不能声称撤销了在途调用。
9. workflow_events 是业务事件，request 内由同一请求锁串行追加，唯一 event_key 去重，bigserial 游标升序；与相应状态同事务。API 每次读取重新校验当前身份和统一申请范围，返回脱敏摘要，不暴露执行密文和工具原始参数。Trace 不能替代事件。

## 否决方案、代价与复核点

否决两个只有内存状态的 interrupt 演示图、浏览器审批后调用 execute、全申请永久 grant、另建队列/执行器、把 preview 待核验当审批关口。代价是新增关口/事件表及业务库与 checkpoint 的显式同步；P2 失败保留效果并阻塞，需要人工核对。未来增加关口类型须继续使用该契约，不能复用 v1 grant 调用新工具。P3-A 可做资产事实/完整只读盘点；P3-B 还须真实 MCP、资源版本条件和新增工具不变量验收。
