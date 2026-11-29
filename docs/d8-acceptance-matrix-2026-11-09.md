# D8 逐项验收矩阵（2026-11-09）

当前结论：D8 通过。仅限隔离验证库和 MockCorp，不启动 D9。页面整组保留 9 passed / 1 failed，失败后的定向零收费 2/2、真实模型未知恢复 1/1 单列，未改写为整组全绿。最终运行源码 hash 为 `5e64f13102b389173e1222d58bc3ec739e7a249dcd074240326f0280b9e22a3b`；完整命令、适用性和失败见报告与 selections。

| 编号 | 必须结果 | 实现/验证方向 | 结果与证据 |
|---|---|---|---|
| F01 | 关闭页面后审批、重新打开补读 | 原事件 + 当前业务投影 | 通过；`api-closeout` closed_page；`p7-2ea8e2c8db` 审批后重开，当前业务成功及遗漏事件可读 |
| F02 | 同时、重复、迟到、乱序不漏不重不回退 | 持久 ID 排序、去重、范围游标 | 通过；`api-closeout` duplicate_same_time/late/cursor/personnel commit；前端去重/迟到测试；无效和过期游标明确 409 resync |
| F03 | API/worker 停止重启恢复原版本进度 | 原持久会话/任务 | 通过；`p7-2ea8e2c8db` 真实 PID 更换、原会话/版本/申请恢复；未知例也实际重启 API/worker |
| F04 | 双标签消息/确认/提交唯一效果 | 原 D2 幂等和 CAS | 通过；`p7-2ea8e2c8db` 两个真实 Edge 标签并发消息、确认、提交，唯一版本/confirmation/申请/订单/付款 |
| F05 | 实际受理后响应丢失，原键核对唯一订单 | 真实 MCP/传输故障 + P7 | 通过；`p7-89c7373a5c` 和模型 `p7-68fd46b863`：实际受理 marker、原 key receipt 查询、1 订单/1 purchase/1 席、余额不再扣 |
| F06 | 部分交付只补剩余、保留付款与原收据 | 原 P8 原申请/后继 | 通过；`p7-67b150dd99`、模型 `p7-68cd60f6ad`：原 1 席保留，后继补 2 席；0 元仍确认+主管/财务；2 订单/2 purchase 不增、原 3 receipt 保留 |
| F07 | 取消/审批过期拒绝旧动作、保留历史效果 | 动作版本复核 + 原执行器 | 通过；`p7-f2bbdef05c` cancel、`p7-17b178ce7c` expired、`p7-90168e0e35` 自然到期旧卡 409；原 P8 paid controls 与部分后继验证已付效果保留 |
| F08 | 撤权/范围变化/迟到响应清理敏感内容 | 每次鉴权、请求代次 | 通过；`p7-3afd121cf2` 真实组织停用、原 200 延后到达且 body hash 不变，页面仍清空，直 API 403；API 模型生成中 scope/business/delete 变化均拒绝 |
| F09 | 删除/过期私聊与业务历史分离 | D2 墓碑/授权摘要 | 通过；`p7-372f6d8c1c`、`p7-07605457c3` 私聊 410、旧动作拒绝、审批摘要 200且无 turns；审批人私有跟进 404；D2/D7 隐私回归适用 |
| F10 | 模型关闭后原 worker 与 grant 到期继续 | 原 worker/P6 | 通过；`api-closeout` unavailable 后原批准执行成功；`expiry-business-final` 原 grant expired、原账号/邮箱保留、唯一撤权实际 receipt，模型关闭；P6 expiry/races/实际 worker kill 重启回归通过 |
| M01 | 真实模型解释未知、导向合法核对 | 独立 D8 费用台账、schema/usage | 通过；`model-recovery-closeout` / `p7-68fd46b863`，mode=model/validated/stop/usage；模型输出实际显示并点击 reconcile 后恢复唯一效果；初始失败和中间 503 保留 |
| M02 | 真实模型解释已交付与剩余、原补正 | 同上，明确确认及原审批 | 通过；`pages-closeout` 成功子例 / `p7-68cd60f6ad`，1 已交付/2 剩余，review_remaining 与合法入口关联，后继实际 succeeded |
| V01 | 桌面/移动真实页面与截图复核 | 本地 HTTP/PG/OPA/worker/MockCorp | 通过；最终 11 个场景选择含新增自然到期；16 张截图实际查看，记录 `visual-review.json`。HTTP/ASGI/MCP 分列，不伪造响应 |
| R01 | 类型、单元、静态、构建及相关回归 | D2–D7/P7/P8/worker/P6 | 通过相关范围；API 22、到期审计1、Python745、前端176、OPA73/73、类型/构建/相关Ruff通过；91/23/57按模块适用性引用，不叠加。全仓既有lint12项保留 |

证据根前缀均为 `tmp/p5-browser/`；命令与审计前缀为 `tmp/d8-20261109/`。最终费用 8 次、预留 USD0.02543670、usage 估算 USD0.0057648、供应商账单 null。底层目录 503 和既有页面时序间歇原因未证实永久修复，详见报告限制；本次必需场景无剩余未测项。
