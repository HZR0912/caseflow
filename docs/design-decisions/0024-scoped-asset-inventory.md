# ADR-0024：显式账号映射、资源事实与独立只读盘点

日期：2026-10-28。状态：已接受（P3-A 本地验收通过），实测见 `docs/p3a-verification.md`。

1. 在现有 MockCorp JSON 业务资源旁增加账号、类型化扩展事实与资源版本。旧资源不补造人员映射、Owner、订阅或会话。版本触发器记录资源变化，不改写旧业务 JSON、收据、审批和审计链。版本首次建立只表示当前观察起点。
2. 人员映射以 tenant/system/external_id/person_id 定位，允许同人多账号及不同人员的冲突声明。供应方账号与内部 Identity 的关系必须显式登记，不按姓名推断。仅具有 assets.manage 能力且有安全/admin 职责、实际组织范围者可管理映射和保护属性；管理动作留审计与版本。
3. 独立 inventory_read_v1 凭证绑定当前主体摘要、租户、目标人员、部门、系统、账号/资源范围、映射及组织版本、页大小和期限。每页供应方重新核验当前目录、OPA 和范围，授权检查先于业务资源读取。它不能用于预演、执行或补偿，原 preview 新建 Ref 限制保持原样。
4. 员工仅盘点本人；主管仅实际管理范围；HR 只读 Identity，finance 只读 Money，security 只读 Identity/Code/Ticket，admin 仍受组织范围限制。资金/费用反馈继续需要 finance.preview_balance，不返回总账余额。能力与角色均来自服务端。
5. 四系统并发、各系统串行分页。页契约包含作用域摘要、版本、observed_at、游标、总量与摘要；游标绑定原观察版本和位置。检测漏页、重复/循环、资源变化、页数/资源预算及超时。整体没有跨系统一致事务，如实记录 per_system_observations，不能当全局一致快照。
6. 持久快照记录原主体、范围、来源和每系统进度；每次读取以当前身份和目标范围重查。变更映射或组织后旧快照不可重用。部分结果保留，并明确 missing_mapping/conflicting_mapping/forbidden/timeout/pagination_incomplete/version_changed。盘点成功不构成破坏性执行授权。
7. 新的 schema 是 HTTP、域服务及后续 MCP 的单一来源。P3-B 必须把本轮实际资源版本、观察快照与 P2 阶段 grant 绑定，再做条件提交；本轮不实现 MCP、撤权/过户/解绑/封禁或回收 DAG。
8. 缺少映射默认 unknown，不能当作“确认没有”。无账号事实必须由相同范围和能力的管理者显式登记 confirmed_none，带版本与审计，已有活动映射时拒绝；后来出现矛盾映射则变为 conflicting_mapping，不静默覆盖任一事实。席位池版本包含关联绑定资源修订，数量相同也不能抹去资源变化。

代价是显式登记与保守的不完整判定；缺事实不会自动猜测补齐。否决全租户 state 下载后浏览器过滤、按姓名关联、把空数组当无资源、复用任意 Plan 预演权限、只检查 HTTP 200 以及盘点成功即允许回收。
