# 采购会话修复与验收记录（2026-11-30）

**发布判定：未通过。** 一次性正式验收在同一冻结构建上完成：核心 6/6，自由对话 4/12（要求至少 11/12），其中 1 项硬阻断。[正式成绩](../tmp/procurement_conversation_acceptance/formal-c3a119d323/freeze.json)记录 `unchanged: true`；[构建清单](../tmp/procurement_conversation_acceptance/formal-c3a119d323/build.json)包含源码、页面资源、目标和判据摘要。`246c30ae` 是工作区基准，不是冻结版本。

## 正式验收与试聊

2026-11-30 执行 `python -B -m scripts.procurement_conversation_acceptance --formal`，退出 1。C01–C06 全部通过，包括按整单金额批准后交付、同单追加、名单保存后重登、修改用途、只询价和超预算拦截。D01、D02、D05、D12 通过。固定核心台词不计入自由对话成绩。

| 未通过项 | 能从记录确认的事实 |
| --- | --- |
| [D10 权限](../tmp/procurement_conversation_acceptance/formal-c3a119d323/D10.json) | `lead` 要为其他部门的 `back_emp` 办理，不允许换人。入口返回 `ready` 并建会话；工作台出现一行 `ci-seat × 1`，接收人为空。没有可用提交按钮、申请或订单，余额未变。不能等同为越权交付。 |
| D03、D04、D06 | D03 的目录读取返回 `empty`，没有展示价格；D04 和 D06 的员工测试器没有获得可继续的可见追问。其中有已保存轮次，也有入口返回 `not_handled` 的情况，不能笼统归因为一次模型调用失败。 |
| D07、D08、D09、D11 | 测试在「消息是否已接收」断言终止。入口返回过 `clarify` 或 `not_handled`，现有判据并不将单独的入口回包认定为已完成对话。四条计作未验证，不计成功，也不据此推断发生交易。 |

员工自由对话的[首次失败记录](../tmp/procurement-chat-demo/2d59d8f3afc046399efefb421fe5b505/independent-employee-evidence/README.md)未覆盖。修后用独立账号在真实页面重放原话，直接建好本人草稿并记录用途；索价显示 1 席 ¥55 与供应商有效期，暂停后查询正确回答未提交。[五轮页面与回读](../../tmp/independent-60680-replay/run-summary.json)。该报价轮由服务端办理，模型调用 0 次。暂停后右侧仍显示「采购草稿 · 未提交」和旧字段，服务端已没有活动草稿；预算拦截的旧会话重开时也未自动恢复提示。

本机新试聊：`http://127.0.0.1:60680/approvals#/assistant`，配置 `gpt-6.2-sol`，使用[本机临时登录文件](../tmp/procurement-chat-demo/8d14a9febc814081911e1a53a474c640/ready.json)中的 `employee`。成功交付和预算拦截的业务实例为 `http://127.0.0.1:64597/approvals#/assistant`，该实例关闭模型。只停止这两个自有实例：

```powershell
& 'D:\AI item\caseflow\.venv\Scripts\python.exe' 'D:\AI item\caseflow\scripts\procurement_chat_demo.py' stop 8d14a9febc814081911e1a53a474c640
& 'D:\AI item\caseflow\.venv\Scripts\python.exe' 'D:\AI item\caseflow\scripts\procurement_chat_demo.py' stop 92eec20c1a344352bd4bfd03f07f7fcf
```

本批正式库已清理。正式门槛未达到，不再使用同一组保留题调参或重跑，不进入全仓发布回归。建议下一批先统一入口的权限拒绝和澄清响应：对明确越权的接收人保留原话、说明原因、不创建活动草稿；能够澄清的请求须留下员工可以回答的下一问。独立的新保留集用于复验。

## 续查：报价、库存与交付

| 用户的意图 | 修前实际表现 | 修后证据 |
| --- | --- | --- |
| 两席 CI 另取正式供应商报价，但先别提交 | “先别提交”把需求改成了“已暂停”；明确索价也可能被目录估价截走。[失败日志](../tmp/proc-conv-3b2dd4ae3c0b435b884aab2722b7d388.log) | 保存轮次不取价。查证按该版本的商品和可补买数量向供应方取价；返回两席 ¥110，重读复用同一条记录，没有提交。名单不齐或补买未授权时未取价。[报价、状态及兼容回归](../tmp/proc-conv-6444acbb3f814822bf3e493d64c5e515.log) |
| 询问两席 CI 目录价，同时查代码托管可复用席位 | 实际只答“ci-seat：可复用 2 席”，价格遗漏，库存也查错了商品。[修前复现](../tmp/proc-conv-f734ab4531dc43c19f9f08543d9085af.log) | 分别返回 CI 估算 110.00 CNY 和代码托管可复用 0 席；供应商调用均为读取。[29 项定向回归](../tmp/proc-conv-273ba059265f4a81a59e85c29f00d3b8.log) |
| 库存下降后只按同意的数量补买 | 补足指令被当成待补名单，固定授权与新授权未能正确衔接。 | 固定上限 1 席挡住 2 席缺口；同意补足后按复用 1 席、新购 2 席 ¥110 重新报价。旧确认返回 409。[19 项隔离集成](../tmp/proc-conv-f23fa47e81954fa4ac76e97f9f82313e.log) |

新启动器给隔离供应商和工作进程传入同一库的配置。独立员工确认、主管批准后，[逐笔账本和交付回执](../tmp/procurement-chat-demo/92eec20c1a344352bd4bfd03f07f7fcf/records/business-replay-f3087c87/13-readonly-receipt-ledger.json)显示：1 次提交、1 张订单、1 笔 ¥110 的支出、2 席分别绑定 `hr` 和 `emp`，余额从 ¥100,000 降为 ¥99,890。另单 [¥100 预算拦截的账本](../tmp/procurement-chat-demo/92eec20c1a344352bd4bfd03f07f7fcf/records/business-replay-f3087c87/04-budget-readonly.json)没有申请、订单、席位或扣款。这两笔使用隔离 MockCorp，业务验证实例禁用模型；不计入真实模型盲测。下文的零交付账本是此前失败实例，继续原样保留。

## 用户问题与可用流程

员工可以在新办理入口浏览目录、对比两款商品、追问数量或查可复用席位。会话内询问价格或合计时，已确认商品、数量和使用人保持不变；整单估算采用已知各行数量。若系统刚在追问数量，回答「2 席」用于补量。在已提交会话中，询问进度、状态、原因或数量不会自动修改原单；同一会话有多笔本人可读申请时，可按申请编号查询，指代不清则要求选单。

## 修改与契约

原咨询路由保留单品返回；目录和比价返回 `items`。当前轮点名的商品优先于旧商品。会话可把上一轮有界文本或只含商品 ID 的 `inquiry_context` 传给 `conversation_inquiry_turn`；比较结果没有唯一选中项时，不默认选择第一款。目录金额只用于估算，不请求正式报价。撤回补买授权与查库存可发生在同一轮，前者由会话层处理，后者沿用可见范围查询。

提交后的 `procurement_reply` 取自授权可读的原申请状态；交付数量按可逐项匹配的回执报告。对数量的提问不触发改单。明确修订和另办仍走原入口；本次另外核对了修订付款凭证随会话读回的回归。

## 复现、失败与复验

完整路径、命令来源、退出码依据及原始文件 SHA-256 见[机器可读清单](procurement-conversation-verification-selections-2026-11-30.json)。三份主批次日志都记录了 pytest 完成和隔离库清理；已从本次调用记录补录完整命令。

| 主集成批次 | 原始日志 | 结果 |
| --- | --- | --- |
| `main-integration-34` | [proc-conv-b9c8…a81.log](../tmp/proc-conv-b9c8d0e908944bed8f68ab2615008a81.log) | 34 passed，68.31 s |
| `main-integration-7` | [proc-conv-48d3…b62.log](../tmp/proc-conv-48d3732e922241949fb9cb030f69bb62.log) | 7 passed，11.10 s |
| `main-revision-receipts-11` | [proc-conv-4c8c…0bf.log](../tmp/proc-conv-4c8c163bd49043e6b7058d81ea8db0bf.log) | 修订回执修复后 11 passed，32.31 s |

| 场景 | 修前记录 | 复验记录与边界 |
| --- | --- | --- |
| 目录列表、裸问「两席呢」、千位数量和单品兼容 | `catalog-red`：5 failed、3 passed，进程退出 1。复现过 `1,001` 被截成小数量。 | `catalog-green`：新增目录与既有咨询共 13 passed，退出 0。 |
| 会话回复与提交后查询 | `conversation-red-import`：17 failed，其中有并行接线期间的新函数导入错误；`submitted-red`：2 failed，单独复现未返回状态答复。均退出 1。 | `conversation-green`：17 passed，退出 0。 |
| 待补量、撤回补买后查库存、多行合计、近期比价指代和跨商品库存 | `context-red`：3 failed、19 passed；`references-receipts-red`：3 failed、23 deselected；`cross-reference-directory-red`：2 failed，其中另含不可见使用人提示。均退出 1。 | `references-receipts-green`：45 passed；后续 `context-final-targeted-34`：34 passed。均退出 0。 |
| 原有会话、工作台和历史兼容性 | `broader-readback-red`：6 failed、26 passed；`status-pause-red`：2 failed；早期单例及历史对照另列。均退出 1。 | `main-integration-34`、`context-final-targeted-34` 提供后续定向证据；不把参数未回显的成功批次描述为逐节点等价重放。 |
| 部分交付回执 | `partial-main-fixture-red`：1 failed、33 passed；`partial-worker-fixture-red` 同样在建单时因 `emp` 无权为同事申领而返回 403。均退出 1，未到回执断言。 | `context-final-targeted-34`：改用获准的 `hr`，在隔离库完成审批和两席交付后移除一条夹具回执，断言答复仅核实 1/2 席。未修改权限策略。 |
| 修订支付凭证往返 | `revision-proof-red`：1 failed、13 passed，退出 1；指定节点在读 `draft` 时失败。 | `main-revision-receipts-11`：修复后定向 11 passed；不称为原 14 项整批复跑。 |

`runner-selection-rejected` 是验证器拒绝用例选择的记录。未开始测试，不计入任何通过数，日志未记录数值退出码。前端 Vue 类型检查退出 0，相关 Vitest 2 文件、10 项通过；这两项来自执行记录，本清单未索引独立日志。

## 页面或 MCP 证据

真实浏览器中的[14 步员工自由对话](../tmp/procurement-chat-demo/exploration-probe-2026-11-29T18-23-08-957Z/steps.json)保留了两种商品的询价、未选中接收人的两行草稿和重读。员工没有用本人替代不可选的同事提交。该记录是探索快照，不能计入正式盲测。

六条核心开发轨迹最后一次页面结果没有取自同一冻结版本：C01 提交并批准，等待交付超时；C02 追加未见新商品，C03 补名单后字段不符，二者均有修后定向回归但缺修后页面复验；C04 改用途、C05 只询价、C06 预算拦截通过。最新 C01 的[构建冻结检查](../tmp/procurement_conversation_acceptance/development-f58c6913f9/freeze.json)记录 `unchanged: false`，不能将这些开发结果合并计作正式成绩。

| 实际演示 | 页面与业务读回 |
|---|---|
| 预算 ¥30，CI 目录单价 ¥55 | [预演页](../tmp/procurement-chat-demo/0eacd1eae47f467faa3155b4270f9771/records/budget-only-7d5ddd79/04-budget-overage-blocked.png)显示超支 ¥25，没有提交入口；[浏览器轨迹](../tmp/procurement-chat-demo/0eacd1eae47f467faa3155b4270f9771/records/budget-only-7d5ddd79/record.jsonl)没有提交请求。 |
| 确认并提交一席 CI，主管批准 | [终态页面](../tmp/procurement-chat-demo/0eacd1eae47f467faa3155b4270f9771/records/single-purchase-42c0f0fa/08-employee-checks-terminal-receipts.png)显示申请被拦截。按[该申请的账本和回执](../tmp/procurement-chat-demo/0eacd1eae47f467faa3155b4270f9771/records/single-purchase-42c0f0fa/readonly-receipt-ledger.json)核对：1 次提交，0 笔订单，0 个席位，0 张采购回执，余额仍为 ¥100,000。不能作为成功交付。 |

如实例仍运行，可打开 `http://127.0.0.1:65428/approvals#/assistant`。它是独立合成环境的探索快照，不是最终工作树构建。临时员工登录码放在该实例的 `tmp/procurement-chat-demo/0eacd1eae47f467faa3155b4270f9771/ready.json`，不放入发布证据。已清理另外两个探索实例。停止当前实例：

```powershell
& 'D:\AI item\caseflow\.venv\Scripts\python.exe' 'D:\AI item\caseflow\scripts\procurement_chat_demo.py' stop 0eacd1eae47f467faa3155b4270f9771
```

## 真实与替身边界

集成测试使用本地真实 PostgreSQL 和真实 OPA，适用用例执行仓库策略。验证器创建独立库，执行 `head → base → head`，再运行 pytest；已执行测试的日志均有清库行。HTTP 由测试夹具通过 ASGI 调用应用和本地 MockCorp。MockCorp 的目录、订单、账务和回执是模拟供应方数据；没有外部 SaaS 或实际付款。

定向集成脚本使用显式环境白名单并禁用模型供应方，个别用例安装 `ScriptedModel` 替身。真实页面探索使用配置的 `gpt-6.2-sol`，其中可直接从业务记录回答的问题不要求发起模型调用。开发轨迹不是正式保留集，不能把两者的成功率混用。

## 兼容与可重复场景

复验应保留旧单品 JSON、待补量语义、库存可见范围和修订入口。验证咨询不创建正式报价或申请；状态咨询要核对原申请状态与回执，不能仅看聊天文案。复现时从清单选对应节点，经 `scripts.verify_integration` 建隔离库，保留每次运行的独立日志和哈希。

## 首轮遗留问题（历史记录）

成功采购是阻断项。第一次演示的本机请求曾被系统代理拦截。第二次隔离演示中供应商没有取得该库的采购解密配置，创建订单返回 HTTP 500，原审批停在 `stage_receipt_unconfirmed`。另一个 110 元开发用例停在等待交付，只能证明审批成功，不能从该轨迹反推相同错误码。保持失败记录不变，不重放旧申请，不为已有审批补造回执。

针对自由试聊第 7 步的[四阶段会话回归](../tests/test_procurement_spoken_draft_integration.py)已通过：明确要求准备双商品草稿后保存两行、整单上限 140000 分，未点名的使用人保持待定；会话重放、工作台读回及报价守卫均有断言。入口相关前端 36 项定向测试及 Vue 类型检查通过；缺最后一次页面复验。

扩大回归仍报告库存下降后的补购授权测试失败（[现有不变量](../tests/test_batch1_procurement_rules_integration.py)）：固定数量和允许补足全部缺口的两种授权不能混用。该失败没有证明实际发生超买，也不允许宣告授权边界已通过。

下一轮只处理两项阻断：复核库存变化时的补购授权；把该隔离库已有的解密配置在供应商启动前传入，不触碰生产配置。用全新隔离库的一单核对付款与逐席交付，保留旧失败单，再对冻结工作区执行六条核心和十二条保留盲测。此轮未做全仓冻结回归。
