# P7 采购办理与接口

本期范围是独立采购及 P5 附带采购。入口 `/approvals#procurement`；登录身份来自服务端。P8 未开发。

## 可操作流程

1. 员工选择商品、数量、用途、费用归属和使用人。数量一且未指定人员默认自用，自审批仍禁止；代他人申请要求当前部门代办权限及真实供应方映射。
2. 获取可信报价，核对报价身份、目录版本、有效期、费用/税费/折扣和整单金额。当前 MockCorp 新目录固定365天、一次预付、不续费；各价格构成是整数分，费用/税费/折扣为零。
3. 确认并提交。低额由实际部门主管审批；达到当前阈值先主管业务确认，再独立财务批准。主管首关后没有订单、扣款或席位；每个关口由 worker 自动推进。
4. 财务复核整单和当前额度，付款后查看逐人绑定结果。库存不足、资格变化、余额不足、过期或改价会有停止原因。已购未分配保留真实订单及扣款，不能显示成功交付。
5. 申请人可“修改并重新报价”，更新商品/数量并重新审批。已付款商品只能引用原订单交付；复用许可零扣款。未知结果必须先按原键对账，期间拒绝修订，避免重复下单。
6. 未开通七天内按原订单申请部分或全额退款，主管及独立财务批准后才回账。开通、比例、超窗或供应商争议登记授权财务负责人进行人工核查；本期不提供绕过批准的人工直接入账。

财务可以读取单租户单 CNY 公司账户及稳定游标流水。可用余额等于余额，没有冻结或部门预算。普通员工不请求公司账户；目录请求与可见账户请求分别加载。授权配置者发布阈值版本，可指定未来生效时间并查看修改理由与历史。执行前重验当前版本，收紧追加财务关口，放宽保留已有关口并记录，不重写已发生事实。

## 入职整单

单人员 P5 表单可附可信商品组合。整单金额统一审批，先按原 P5 开通基础资源，随后采购与绑定；原有账号、权限、映射和临时授权不作为付款失败的补偿目标。

多人需求由有范围的 HR/主管在采购页选择已确认人员清单，各商品数量等于人数；父申请按整单付款，等待交付。各单人员 P5 在表单填写“原整单采购编号”，请求体为 `procurement: { demand_request_id: "父申请编号" }`。子申请按父整单金额重验当前批准链，只绑定原订单，不重新付款；原财务/主管撤权后不得继续交付。钱款、父订单和每位人员收据均保留。

## API 契约

| 路由（前缀 `/v1/procurement`） | 作用及授权 |
|---|---|
| `GET /capabilities`、`/catalog`、`/threshold`、`/people` | 当前身份能力、可信商品、规则及可分配人员；供应方服务身份必须同租户 |
| `POST /quote` | 商品/数量换取独立签名报价，客户端不提供价格 |
| `POST /requests` | `lines[]` 包含 `item_id,quantity,quote,assignee_ids` 或 `reuse_order_id`；`purpose,expected_total_cents` 明确确认；支持 `department_id,exception_reason,onboarding_person_ids`；必需 `text` 和 `Idempotency-Key` |
| `GET /requests` | 服务端可见的采购申请及办理进度 |
| `POST /requests/{id}/revise` | 原申请人创建关联新申请，停止旧未执行授权；未知效果先对账，已付款商品引用原订单 |
| `GET /available-licenses` | 按归属、商品、部门、期限及容量查询可复用许可 |
| `POST /requests/{id}/refunds` | `order_id,amount_cents,reason` 加业务幂等键；有原付款收据；结果为新的审批申请或有负责人的人工审核 |
| `GET /requests/{id}/manual-reviews` | 真实人工审核记录，不代表退款已发生 |
| `GET /account`、`/ledger?limit=20&after_id=0` | 授权财务；单租户单 CNY；流水 `next_after_id` 稳定翻页 |
| `POST /threshold` | `threshold_cents,reason,effective_from?`；`finance.policy.manage`；追加版本与审计原子提交 |

查看、审批、取消及事件继续使用共享 `/v1/approval-requests/{id}` 系列。审批请求带冻结 `plan_hash`、当前 `gate_id` 与 `operation_id`。重放不产生第二笔资金效果。页面刷新/重新登录后从服务端恢复；幂等键与内容指纹用于相同提交重试。

## 迁移和部署

新增 0027（账务不可变保护、真实期初余额、关联修订、规则观察）和 0028（退款人工审核）。不回改 0026 及以前迁移。历史无报价计划/原收据/制度仍保留；新采购必须有可信报价。历史默认 `@1` 按原申请阈值快照解释，新默认是独立 `@default-500000-v1`。新目录条款会改变目录版本，在途未付款旧报价须重新确认；已付款订单不重签、不重购。

API/worker/MockCorp 使用同一 `AUTH_CREDENTIALS`、供应方签名密钥、数据库与现行 OPA。受限 `system_executor` 不获得通用付款权。`MOCKCORP_TRANSPORT=mcp_stdio` 启用 SDK initialize/list_tools/call_tool；HTTP 不算 MCP 验收。MCP 子进程显式传递受信供应方配置；Compose 的 API、worker 与供应方共享期初余额、代码席位限额、邮箱域和故障开关。新制度随镜像 `data/policies` 发布；外部 RAG 索引部署时须重建，不能继续服务旧索引。

验证数据库只运行 `uv run python -m scripts.verify_integration ...`，脚本随机建自有库并完成 head→base→head 后测试和清理。不要用已有业务库做 downgrade。精确命令及证据见当日验收报告。
