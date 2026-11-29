# D6 收尾验收报告（2026-11-08）

D6 通过。临时授权修复后的真实模型完整页面、转岗真实模型完整页面两个缺口均关闭。因为本轮真实模型诊断触及 D6 查询 schema 和候选前置条件，四个真实模型 API 和离职模型页面也已在最终相关源码上重新实测。具备进入 D7“审批运营工作台与统一业务投影”的条件；本次未启动 D7。

## 输入、输出与本轮改动

输入为隔离 MockCorp 人员的自然语言目标、当前授权目录及 HR/模板/真实盘点。输出为有 observations/evidence refs 和适用版本的持久草稿、D2 proposal/preview、明确确认及原 P6 审批执行结果。模型不执行、不替接收人签字。只操作 scripts.verify_integration 随机创建的 caseflow_verify_* 自有库，每批 head→base→head，退出只清理本库。

本轮源码/测试改动共九个文件，逐文件 SHA256 见 final-baseline.json 与 final-source-applicability.json：预算薄封装及单元测试、D6 浏览器脚本/审计断言、D6 目标测试、model/personnel_context/protocol/reasoning。模型首轮必须先查询目录；select_person 需真实多候选或不完整观察；已观察到人员阻塞时，D6 结论 schema 仅允许 missing_evidence。原候选编译拒绝和权限来源验证保持，未改原执行器、审批、worker、grant/expiry 或普通转岗范围收敛。

原临时授权范围修复经复查正确，继续保留原身份、原范围及真实 grant 事务登记的精确目标范围；普通转岗仍执行原范围收敛。原末端等待也继续使用有界、状态驱动的 90 秒 completed 等待，超时保存最后申请状态、数据库审计和 worker 诊断，不接受 reclaiming，不增加超时。新增断言核对独立 grant、岗位/部门、接收账号映射、重复提交和精确到期收据。

迁移 head 为 0034_onboarding_batches，无新增结构、无历史迁移修改。设计决定见 docs/design-decisions/0050-personnel-assistant-evidence-and-temporary-grants.md。原失败报告、原 selections 与原证据索引字节未覆盖。

## 最终确定性与兼容验收

| 层级 | 实际结果 | 本轮或沿用批次 |
|---|---|---|
| 最终 D6 两文件完整业务/安全组 | 14 passed，0 failed/errors/skipped，exit 0 | closeout-d6-final-deterministic-r3 |
| 最终 D2/D3/D4/D5 八文件完整兼容组 | 79 passed，1 个保留的 serializer warning，exit 0 | closeout-assistant-regression-r4 |
| 最终 Python 非 integration 单元 | 703 passed，705 deselected，exit 0 | closeout-unit-all-r3 |
| 相关 Python 静态/格式 | 八文件通过，exit 0 | closeout-final-static-r1 / closeout-final-format-r2 |
| 前端类型检查、构建 | vue-tsc + vite build，exit 0 | closeout-types-r1 / closeout-final-build-r1 |
| 原生命周期完整组 | 109/109，exit 0；原运行代码/测试未改，沿用 | lifecycle-regression-final-r2 |
| 原转岗/双范围/转移边界完整组 | 20/20，exit 0；相关原代码/测试未改，沿用 | role-change-regression-final-r1 |
| 原 expiry/races 完整组 | 9/9，exit 0；相关原代码/测试未改，沿用 | expiry-regression-final-r1 |
| 原核心/P8、前端单元、OPA | 核心14/14，前端158，OPA73/73；逐节点原证据沿用 | reused-evidence.json / 原 selections |

完整命令 argv、退出码、开始/结束时间、配置和逐项 JUnit 保存在 command-index.json，原始命令文件均在 tmp/d6-20261108/closeout-*。没有把中断批次或单例称为完整组通过，也没有将重叠组相加为唯一用例数。

零收费预检与真实模型结果分开：脚本补强后临时授权在 closeout-scripted-two-pages-r2 对应节点通过，转岗在 closeout-scripted-role-r3 通过；前一整批仍如实为失败。后续仅转岗尾部分支修正，temporary-script-path-consistency.json 证明临时脚本路径保持。原三条替身页面和受保护页面证据继续保留。替身仅排除脚本问题，不计真实模型通过。

## 四个真实模型 API 样本

closeout-api-final-r2 完整四例 4 passed / 0 failed/errors/skipped、exit 0。普通离职、受保护阻塞离职、转岗差异、明确期限临时授权均 mode=model、deepseek/deepseek-flash、status=completed；每例实际 3 次模型、2 次工具 people/personnel_context，finish_reason=stop，schema=validated。完整候选引用 e1.0/e2.0；阻塞例据实解释并无 candidate。四例建议前后业务快照相同，没有未经确认的业务写入。

原始证据在 tmp/d6-closeout-20261108/api-final-blocker-fix/，逐例模型、usage、schema、实际工具和 decision 见 real-model-api-summary.json。协议明确为 ASGI API + 真实模型 HTTPS + PostgreSQL + OPA + MockCorp ASGI inventory，本层不声称 MCP 或浏览器通过。

## 三条最终真实模型页面

实际命令（由 scripts.d6_verify 记录，真实模型 opt-in，单轮限制保持）：

```text
.venv\Scripts\python.exe -m scripts.verify_integration tests/d6_model_browser.py::test_real_model_personnel_browser[temporary_access] tests/d6_model_browser.py::test_real_model_personnel_browser[role_change] tests/d6_model_browser.py::test_real_model_personnel_browser[offboarding] -q -x --junitxml=tmp/d6-20261108/closeout-real-pages-final-r2.xml
```

本完整批次 3 passed / 0 failed/errors/skipped，exit 0。三例均 mode=model、deepseek/deepseek-flash、completed，实际查询 people/personnel_context，三次模型响应均 stop/validated。每例真实模型持久草稿 request 与页面 proposal_input.request 逐字段一致，fields_overwritten_by_test=[]，preview.context_digest 与草稿相同；工具观察、资源标识、版本、期限和证据真实进入方案。确认前零业务效果，原审批后执行。没有拦截关键业务响应。

临时授权目录 `tmp/p5-browser/d6-model-temporary_access-35e7157436`，turn `e300d057-77ad-4151-b3e8-422344f27bc1`。按明确四分钟真实墙钟期限，原 new_access 由目标部门有权身份批准，grant 绑定实际新增成员及 source receipt；模型关闭后重启 API/worker，原 worker 扫描真实到期任务。已核实原到期申请 completed、对应 grant expired，仅该新增成员实例回收；原成员、账号、岗位、部门及其他独立 grant 保留。唯一成功到期收据绑定准确成员；重复 worker 收据和资源状态不增加，页面刷新显示真实完成及到期状态。没有手改数据库状态或期限，没有收费模型轮询。

转岗目录 `tmp/p5-browser/d6-model-role_change-4966a8a2bb`，turn `496f2bb7-b2b3-4df1-a4bb-df3469ad76a1`。源/目标模板和 HR 版本来自观察；保留独立仓库权限，撤销源仓库成员与对应范围，新建目标仓库成员及独立 grant。HR 确认、模型选出的合格接收人本人接受、source lead/destination lead、原独立安全及 new_access 依次通过。new_access 未批准前目标成员不存在；该阶段合法已审批源撤销/交接按原链进行，未把它误称全程零写入。接收账号别名通过实际 confirmed account-link 映射到底层身份，工单实际归属与其一致。最终人员部门 back、岗位 destination_engineer，源 grant 仅在精确撤销收据证明后变 revoked，其他独立授权保持。重复相同确认提交指向同 request_ref，重复 worker 没有新业务效果，刷新及 API/worker 重启状态一致。

离职目录 `tmp/p5-browser/d6-model-offboarding-a7eb2ddeef`，turn `35148596-a2c6-429f-9ff9-7291fae32da8`。本轮因 D6 查询路径修正重新实测，原历史通过未用于代替最终结果。原接收确认、主管/安全/身份独立关口后 completed/succeeded；未结工单交接、成员回收、账号禁用和唯一业务收据均核对，重复 worker 及刷新/重启通过。

完整审批轨迹、资源前后、grant、精确范围、接收映射与收据在各目录 verification.json 的 personnel/final/stages/audits/receipts 中；页面截图、脱敏网络、API/worker/MockCorp 日志均逐文件索引。页面与供应方盘点使用真实 HTTP；worker 日志确有 mcp_initialized/mcp_tools_listed/mcp_tool_completed，MCP 声明仅覆盖这些实际 stdio worker 调用。助手冷启动 MCP 盘点仍未声明验收通过。

## 失败、诊断与再次实测

本轮脚本补强最初两次发现断言错误：把合法源 grant 撤销误判为必须不变，以及把接收账号别名直接同底层身份比较。保存原脚本、原失败页面和 audit-assertion-failure.json / receiver-assertion-failure.json 后，按真实撤销收据及 confirmed 账号映射修正，完成上述零收费完整页预检。

第一次付费临时页面在无目录观察时返回人员歧义，保存 premature-ambiguity-diagnosis.json；最小复现三项失败后，收紧首轮 schema 和目录歧义依据。随后 API 受保护样本在真实 blocker 后仍提候选，原 compiler 正确拒绝，无业务效果，整例不能算通过；保存 protected-candidate-diagnosis.json，先复现 schema/envelope 问题，再仅收紧 D6 有阻塞时的模型可见 schema。相关35项通过；最终四个 API 与三条模型页面已重新实测。未放宽服务端拒绝、审批或权限。所有失败预留继续保留。

中间 D6/兼容组运行期间源码发生过修复，其通过仅作为历史，不作为最终完整组结论。本轮最终 D6 r2 为13 passed/1 failed：临时候选的夹具模板 PUT 在助手前收到403 approval_policy_denied。原通用错误未保留下层 OPA reason，无法证明具体底层原因；当时保存只读库现场，无 supplier_unavailable 快照，不能归为历史分页问题。未改变运行代码、权限或超时，添加仅保存返回值的诊断插件，最小复现1 passed，随后完整 r3 14/14通过。policy-failure-diagnosis.json 与 policy-d6-full-r3.jsonl 保存完整复验的 OPA reason/degraded/latency。该次孤立拒绝仍是历史未定位依赖风险，不声称永久修复。

原109项的分页 supplier_unavailable 底层传输原因继续保留为历史未定位风险，原失败与后续完整109/109均保存。未吞异常、跳过完整性检查或增加无界重试。全仓 Ruff/格式的无关历史 review probe 问题、OPA 历史格式差异，以及本次兼容组的 Pydantic roles tuple/list warning 均未伪报修复。

## 源码、配置与原证据适用性

HEAD `8c1339d1a0f7e08d51340d28680e9dde09d3411a`，相关运行源码分类指纹 `7e6b23b2f1b8eb5239ccefee2d21a76dd0dde9c803dba66cef280885face49bc`，含测试/脚本与未跟踪文件的完整相关内容指纹 `69ddb9586742c4f477035eb5cf7f498c12199dae80c559b12d30ebb73129e5b7`。dotenv SHA256 `0c0c05875760f251c567654b854b4507f8e929f37880d680da0c36d39884717e`，只记录哈希，不记录配置密钥。最终 API、三页面、D6完整组、79项兼容组与703项单元均 before=after=此完整相关指纹。前端构建后后端有改动，但前端输入未变，frontend-dist-manifest.json 记录产物哈希，不称这些不同完整批次完全相同。

原四个 API 和原离职页面因本轮 D6 查询变更已降为历史，并全部重新实测。原 P6/P8 执行器、范围完成、grant/expiry、审批、worker 和对应测试字节未变，故原109、20、9及P8逐项结果继续适用。采购/入职模型 envelope 前后字节相同见 final-query-fix-impact.json；受影响共用路径另有最终79项兼容组。未因新增报告或预算审计改变目录哈希而机械废弃不受影响证据，也未忽略实际运行代码变化。

开始与收尾 git status -sb；初始相关505文件均仍存在，只改授权范围九个相关文件，原迁移与HEAD保持。无 reset/clean/stash、提交或推送。AGENTS 与验收矩阵追加当前结论，保留历史。工作区、预算和原报告保护检查见 worktree-protection.json。

## 费用与停止

沿用原 `tmp/d6-20261108/model-call-budget.json` 和预算ID `d6-cumulative-fee-capped-20261108`。用户追加USD0.15后 cap_changes 在原锁、fsync/原子替换下记录0.30→0.45，保留最初59条及全部后续失败预留。新 attempts 实际记录 API/adapter application_budget_usd=0.45、round_usd=0.06；runner/API/适配器共用新上限。应用每轮3模型/6工具/900输出token、8秒工具/12秒模型/45秒总时限保持。

最终累计 87 次调用，**累计保守预留 USD 0.37588650 / 0.45，可用预留 USD 0.07411350**；本轮新增28次，新增预留USD0.08098800。全部有usage，按配置价格的用量估算合计 **USD 0.0733377**。供应商最终账单未取得，预留及估算均不表述为最终实际消费。不挪用D3/D4/D5，不释放历史失败预留。最终必需模型场景通过后已停止收费调用。

交付：本报告、docs/d6-closeout-selections-2026-11-08.json、tmp/d6-closeout-20261108/evidence-index.json。验收矩阵全部必需项已逐项关联新结果或经适用性核对的原结果；没有未完成的D6必需业务验收节点。上述历史依赖风险保留，D7可作为下一独立阶段，本次未开始。
