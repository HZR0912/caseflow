# T01–T03：采购只读咨询验证

## 用户问题与可用流程

`ci-seat` 目录单价 5,500 分；同页追问“那两席呢”重新查目录并返回 11,000 分估算。咨询库存按当前身份可见范围汇总已购可复用席位。采购审批咨询搜索现行采购条文并校对原文区间；整单审批类问题另返回租户当前生效阈值。既有非采购问题仍使用 `/v1/policies/search`。

## 修改与契约

`apps/api/procurement_inquiries.py` 提供 `POST /v1/assistant/inquiries`，不接收办理会话或身份参数。`apps/web/src/procurement-inquiry.ts` 导出 `requestProcurementInquiry(write, { topic, text, item_id? }): Promise<ProcurementInquiryResult>`。咨询结果以 `topic` 和 `status` 区分；`status` 为 `found | empty | incomplete | unavailable | denied`，其中 `incomplete` 的 `next_action` 为 `ask`，其余为 `none`。认证和输入校验错误仍按原 HTTP 约定抛给调用方处理。

价格结果只有 `item: {item_id, name}`、`quantity`、`unit_price_cents`、`estimate_cents`、`currency`。T04 可在当前身份及页面内存保留 `item_id`，不继承估价、数量或授权。库存结果只有 `items: {item_id, available}[]`；T05 与咨询共用 `apps/api/procurement.py::read_available_licenses`，T05 还按办理目标部门核对足量，不得拿全可见范围的数量代替具体办理条件。共享库存接口 `complete` 直接反映该读取结果。制度返回 `EvidenceExcerpt` 可读的 `items`；审批分级另返回 `approval_threshold: {threshold_cents, policy_version}`，应将实时阈值与条文中的默认值分开呈现。

`apps/api/policies.py` 复用现有权限决策和原文区间校验，仅新增可选候选过滤；标准检索不启用过滤。无数据库迁移或 Rego 变更。本任务未编辑 `main.py` 或三个共享 Vue 组件；主代理的变更已在当前工作树挂载咨询路由。

## 复现、失败与复验

T01 后端在自有隔离库因咨询模块缺失而红，前端因辅助模块缺失而红。T02 预期 `found` 而占位返回 `unavailable`；补测发现旧库存端点在缺订单证据时错误报告 `complete: true`。T03 在实现前因审批咨询返回占位 `unavailable` 失败。最终同一批次后端 10 passed、前端 2 passed，均退出 0；`vue-tsc --noEmit`、`vite build`、定向 Ruff 均退出 0。原始日志与命令、退出码、SHA256 见同目录 selections JSON。首次尝试使用现有隔离浏览器栈的默认账号时鉴权失败，该日志保留，未计为红测。

## 页面、MCP 与真实边界

后端是真实 FastAPI 路由、独立 PostgreSQL、OPA 和进程内 ASGI MockCorp，测试发出真实目录 GET 并核对供应方、申请及会话前后状态。库存故障用自有数据库缺证据样例及不可达 OPA 地址复现。前端仅测试注入的 HTTP 调用器。未执行真实浏览器或 MCP 验收；未使用付费模型。隔离库由 `scripts.verify_integration` 创建、迁移并回收，自有 PostgreSQL 容器已停止。

## 兼容、复现与待验证边界

本次定向组包含原政策检索和原许可复用回归。咨询只反映读取时刻，后续办理仍须重新鉴权、核实部门、人员和库存。价格仅对目录可识别商品与当前页明确代指提供估算；制度只检索已发布采购语料，没有匹配不生成解释。共享 UI 入口分类、页面呈现、跨页面身份隔离、T04/T05 工作流和全量测试仍由主代理验收；未作 Git 提交。
