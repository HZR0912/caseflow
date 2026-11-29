# P6 转岗闭环修复与最终验收（2026-10-31）

工作目录 `D:\AI item\caseflow`；时区 Asia/Shanghai。本报告保留 10 月 30 日历史报告，最终准入只采用本次最终代码的实际运行证据。

当前状态：P6 实现与本轮验收完成。P7 采购功能未开始；基于本报告记录的本地验收范围，P6 满足进入 P7 的准入条件。

## 用户问题与办理流程

- 同部门新增仓库与跨部门转岗都从现有人员入口办理。可信 HR/岗位模板与完整盘点确定最小差异，共同与无关权限保留。
- HR 确认 → 逐资源指派/接收 → 源/目标主管各确认 → 主管交接与已批准失败策略 → 源 foundation/access → 目标 new_access → 同事务更新岗位、部门、主管、账号部门。所有账号保持可用。
- 旧权限已处理但新授权拒绝/供应方失败时，独立办理人先按原键对账；未发生新增效果才生成 P4 精确恢复计划，另经安全批准。第三方 revision/期限变化会阻断，真实效果和责任人保留。
- 新授权已提交、丢响应或进程退出时，原收据与台账保留；重启对账不再授权。已停止的申请须经 HR 新申请及双方新确认，仅办理未完成部分；全部外部效果齐全时只投影事实。
- 新授权与恢复权限均使用真实成员实例、来源收据和原期限接入既有到期台账。订阅继续 pending_disposal，负责人明确，不宣称停订/退款。

## 修改范围与契约

| 范围 | 文件 |
| --- | --- |
| 双侧差异、执行范围、完成事实 | core/access_lifecycle/personnel.py、role_change.py、runtime.py、scopes.py |
| P4 恢复、重新办理、期限及对账 | core/access_lifecycle/role_recovery.py、service.py、provider.py、expiry.py；apps/api/access_lifecycle.py |
| 受限新增与实际盘点 | core/assets/operations.py、workflow.py、scope.py、evidence.py；apps/mockcorp/asset_operations.py、inventory.py；core/graph/contracts.py、approval_service.py |
| 多受管资源与当前身份 | core/memory/models.py、organization.py；apps/api/auth.py |
| 人员 API/页面 | apps/api/personnel.py；apps/web/src/PersonnelPanel.vue、StageTimeline.vue、RequestDetail.vue、workflow.ts；审批详情按真实业务显示源岗位、目标岗位、新权限/恢复关口，不再套用入职文案 |
| 策略 | policies/authz.rego；tests/policies/asset_stage_test.rego |
| 新验收 | tests/test_p6_dual_scope_integration.py、test_p6_transfer_boundaries_integration.py；tests/p6_browser_acceptance.py；scripts/p6_browser_acceptance.mjs、p5_browser_acceptance.mjs |
| 兼容和设计记录 | docs/p6-personnel-contract.md、ADR 0034；保留 ADR 0030–0033 的历史边界 |

新增迁移 0023/0024/0025；没有改写旧迁移。0023 保存逐人员资源范围与恢复记录，并允许多个受管资源但仅一个默认值；0024 仅替换新成员精确围栏的 NULL 比较；0025 关联新人员确认与停止的原执行。

新增 `code.grant_member`，只允许真实人员转岗计划的 `new_access` 独立安全关口；`access` 不能调用它。
`POST /v1/personnel/requests/{id}/department-review/{source|destination}` 各用实际部门主管与 expected_version。
`POST .../{id}/recovery` 生成独立恢复审批，`POST .../{id}/replan` 生成新的 waiting_hr 人员申请；通用 P4 入口拒绝绕过。
读接口返回双方确认、逐项范围/权限/期限、执行收据、恢复执行状态/原因与下一责任人。

历史计划、plan_hash、cf7 幂等键、checkpoint、制度引用、审计和收据均保留。缺新模板绑定字段的历史同资源计划按原字段校验，不重算历史哈希。已取消/过期关口不因恢复或重启重开。

## 环境与真实/替身边界

本次 PostgreSQL 本地连接恢复可用；每次集成命令由 scripts.verify_integration 生成随机 caseflow_verify_* 数据库，执行 head→base→head，结束只删除该命令自有库。未迁移/清理演示库、其他随机库或已有工作。

实际使用 PostgreSQL、独立进程 OPA、现有持久 worker、MCP stdio 独立供应方进程和 MockCorp 的条件事务/持久收据。浏览器使用实际 Edge、HTTP API、真实构建页面及独立 API/worker。MockCorp 是明确的本地供应商模拟系统，不代表真实付费供应商；没有付费调用。

测试身份与初始组织/资源通过隔离 fixture 的现有域服务和受权登记 API 初始化。时间流逝、外部 revision 变化、供应方提交后丢响应和进程退出是显式故障注入，不能作为成功证据；业务申请、审批、恢复、授权与到期均走现有 API/worker/MCP。非集成测试保留其内存/HTTP/LLM 等替身；前端组件测试的 mock 仅证明交互，页面办理以浏览器验收为准。

## 本次运行记录

诊断运行与最终回归分列，失败批次不会被改称全绿。

| 命令/证据 | 本次结果 |
| --- | --- |
| verify_integration tests/test_p6_dual_scope_integration.py；tmp/p6-dual-interim.xml | 9 passed；随后继续改动，属于诊断证据 |
| verify_integration 两个新转岗文件；tmp/p6-transfer-expanded.xml | 首项失败：跨部门保留资源的 Owner 元数据不可读；已修复精确来源范围 |
| verify_integration 两个新转岗文件；tmp/p6-transfer-expanded-r2.xml | 17 passed、1 failed（1043.57s）；同部门完整盘点使用了不具财务读取权的测试身份，已改用该部门真实 finance+security 办理人，断言未变 |
| verify_integration -m integration；tmp/p6-integration-final.log | 中断批次，未完成、无完整 JUnit；新 P6 HR 限制误伤旧 P4 无 HR 记录的恢复契约，不计入最终通过。旧 runner 未打印库名，中断时未获得 finally 删除证明，未猜测删除其他随机库；runner 现已打印创建库名 |
| verify_integration tests/test_access_lifecycle_integration.py -k undo_difference -q -x；tmp/p6-p4-restore-repaired.xml | 修复后 3 passed、11 deselected，117.88s；P6 仍强制 HR/期限，旧 P4 无 HR 的原契约兼容 |
| verify_integration tests/p6_browser_acceptance.py；tmp/p6-browser-final.xml | 1 failed，80.75s；重启 worker 持锁期间页面审批返回明确的 approval_busy_retry。浏览器现在仅对这个响应重新读取再点击，其他错误立即失败，仍要求真实 200 与持久效果 |
| tmp/p6-browser-final-r2.xml；tmp/p6-browser-transfer-diagnostic.xml/r2.xml | 分别暴露表单下拉定位、旧进程探针缺 dry_run 参数、事实切换后申请状态尚未投影的真实读取窗口。均保留原失败，不作最终通过；定位与探针已修正，完成状态现在与 HR/目录在原事务提交 |
| verify_integration tests/p6_browser_acceptance.py -k cross_department；tmp/p6-browser-transfer-diagnostic-r3.xml | 2 passed、2 deselected，241.32s；实际终止 worker 后收据对账成功、独立拒绝后的最小恢复成功；随后继续完整页面组 |
| uv run pytest -m 'not integration' -q --tb=short --junitxml=tmp/p6-nonintegration-final-r3.xml | 538 passed、446 deselected，97.51s |
| uv run python -u -m scripts.verify_integration -m integration -vv -x --tb=short --junitxml=tmp/p6-integration-final-r3.xml | 446 passed、538 deselected，7761.78s（2:09:21）；退出码 0。脚本创建随机 `caseflow_verify_*` 库，迁移 head→base→head，日志确认仅本次隔离库已删除 |
| tmp/p6-browser-final-r3.xml | 真实浏览器 4 passed，432.132s；含离职办理与接收人失效、跨部门成功及 worker 重启对账、拒绝后受控恢复页面场景 |
| uv run python tmp/p6_evidence.py verify tmp/p6-integration-final-r3.xml tmp/p6-browser-final-r3.xml | 预期 450/唯一 450，实际 450/唯一 450；passed 450，失败/错误/跳过 0，重复/遗漏/意外 0；源码快照 311 文件、SHA-256 `46c35771264b8f3d4e2d141aad6c1dce09e36e8c2c12fa64ea426445d1abb015`，源码变更 0 |
| npm test --prefix apps/web -- --run；tmp/p6-web-final-r4.log | 13 文件、74 passed，5.54s |
| npm run build --prefix apps/web；tmp/p6-web-build-final-r4.log | vue-tsc 与构建成功，55 modules；index-CYNPBgXQ.js |
| opa.exe test policies tests/policies -v；tmp/p6-opa-final-r2.log | 53/53 passed |
| uv run ruff check . | 已通过；最终冻结后复验 |

完整集成收集清单：tmp/p6-integration-collected.txt（446 项，另有显式浏览器 4 项）。最终按 nodeid 与 JUnit 核对并集：预期唯一 450、实际唯一 450；无遗漏、重复、意外项、失败、错误或跳过。早期失败/中断批次仍保留在上表，不计入最终证据；最终 r3 是修复后的完整串行复验。源码快照和逐案结果见 `tmp/p6-final-source-r4-sha256.json` 与 `tmp/p6-final-evidence.json`。

## 可重复成功与关键失败

执行上述隔离脚本选择对应测试，均自建有效旧/新模板与实际审批身份：

1. `test_transfer_new_resource_success[back/front]`：跨部门/同部门新增；保留无关权限、实际账号可用、岗位/部门/主管/账号声明一致，并按原新增收据回收到期权限。
2. `test_valid_target_template_does_not_replace_department_approval[source/destination]`：目标模板有效，缺任一侧批准零业务效果，源主管不能代签目标。
3. `test_fresh_valid_target_plan_stops_when_trusted_bindings_change`：审批人撤权、目标模板变化、接收人失效、Owner revision 冲突均阻断。
4. `test_cross_department_owner_handover_precedes_revoke_and_grant`：Owner/工单先交接，成员后撤，目标最后新增；核对实际元数据与收据顺序。
5. `test_declined_new_access_receipt_restore_or_explicit_block`：新关口拒绝后允许恢复；第三方 ABA 与原期限失效分别阻断。
6. `test_supplier_rechecks_target_owner_and_restore_rechecks_original_term`：在网关校验后制造真实 Owner 成员变更，供应方拒绝新增；独立恢复后保留第三方修改，恢复批准后期限再变则拒绝。
7. `test_new_grant_reconciles_one_effect_and_ledger_after_restart`：供应方提交后丢响应/worker 退出，重建 worker、补扫与重复唤醒仍一份授权和一条台账。
8. `test_stopped_transfer_replans_only_unfinished_grant_with_fresh_reviews`：原撤权只执行一次，新申请重新确认后仅新增。
9. `test_committed_grant_then_stop_reconciles_forward_without_regrant`：已提交新增后取消，恢复入口先对账并拒绝盲撤，新双方确认后仅补人员事实。
10. 浏览器的跨部门成功与恢复，以及原离职成功/接收人失效；同时回归原到期、续期竞争、同资源调权、零效果转岗、P4/P5/P2 与其余集成。

## P7 准入

准入：可以进入 P7。跨部门和同部门新增资源成功、有效目标模板下的双侧批准拒绝、审批人/模板/接收人/Owner 变化阻断、最小差异、源事实延后切换、受限恢复成功与第三方/期限变化阻断、丢响应/worker 重启幂等均通过 PostgreSQL/OPA/worker/MCP 集成验证；实际页面成功与失败恢复流程通过浏览器验收。原离职、到期/续期竞态、同资源调权与零外部效果转岗通过 446 项完整集成回归。

本准入仅覆盖当前本地 MockCorp 供应方模拟、真实 PostgreSQL/OPA/worker/MCP 进程和本地浏览器闭环，不代表真实付费 SaaS/身份供应商验收。P7 依赖采购域独立契约、审批/退款与账务边界及供应商接入设计；不得复用 P6 人员授权来隐含采购付款权限。

最终源码冻结：`tmp/p6-final-source-r4-sha256.json` 保存 311 个实现/测试/迁移/策略与配置文件的 SHA-256，聚合值 `46c35771264b8f3d4e2d141aad6c1dce09e36e8c2c12fa64ea426445d1abb015`。最终逐案核对结果为 `tmp/p6-final-evidence.json`；先前冻结前的失败批次只作过程记录，不取代本次结果。
