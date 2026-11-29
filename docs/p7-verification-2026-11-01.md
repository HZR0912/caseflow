# P7 修复与实际验收（2026-11-01）

本报告覆盖原路线图 P7 十项与当日复核的33项；不包含 P8。**原定 P7 在本地 MockCorp 范围内验收通过**：付款、实际交付、追加账务、异常恢复、P5/P6衔接及真实页面均有当次执行证据。代码基础 HEAD 为 `8c1339d1a0f7e08d51340d28680e9dde09d3411a`，分支 `main`。接手时已有大量未提交及未跟踪的 P0–P7 成果，全部保留；没有 reset、clean、提交或重写历史迁移、计划、收据、审计与已发布制度。文件出现在 git status 并不代表全由本次新增。

## 用户现在可以办理的流程

入口 `/approvals#procurement`。员工选择商品、数量、用途、使用人、费用归属，取得并确认可信报价；自己使用是合法路径，自审批仍禁止。低额经实际部门主管批准后自动付款及逐人交付；达到阈值先主管确认业务必要性，worker 在零订单/扣款/流水/席位变化下推进，再由独立合格财务批准付款。没有合格审批人维持待分配，不回退到 admin/security/HR。

申请、报价、审批、订单、席位、异常、阈值历史及流水从服务端恢复。普通员工可加载目录与本人报价，不请求无权读取的账户。财务可分页查账，具备 `finance.policy.manage` 的配置者发布规则及未来生效时间。

规则收紧追加必要财务关口并停用旧写授权；放宽也保留既有关口和观察记录。改价、过期、资格变化或数量/商品变更通过关联新申请重新报价、确认和审批。原计划与成功事实保留；结果未知先按原键对账；已付款商品只引用原订单继续交付。绑定失败显示已购未分配或部分交付，复用剩余许可不再扣款。

P5 可附可信整单采购。多人需求先冻结父申请人员清单与整单报价，单人员 P5 用 `procurement.demand_request_id` 引用原付款订单，只绑定该人的席位，不按人拆金额付款。原父批准链及当前规则仍须有效。新购临时许可进入原 P5 授权台账，由 P6 到期按原收据限定解绑，不影响其他人席位、账号或权限。

未开通七天内的原订单退款须主管及独立财务批准，按真实退款收据追加回账。开通、比例、超窗或供应商争议登记具备授权的财务负责人，进入人工核查；不会显示已退款或虚构余额。

## 原 P7 十项对应实现与证据

| 原任务 | 实现与验收重点 | 主要证据 |
|---|---|---|
| 1 独立采购事实与规划 | 商品/数量/用途/费用部门/逐行使用人；共享 LangGraph、approval_gates、执行器 | `test_p7_procurement_integration.py`、repair、completion；真实页面 |
| 2 可信报价、复用许可 | 独立 UUID，租户、商品/供应商、整数价格构成、目录版本、有效期签名；映射和可分配范围；逐人绑定收据 | 同秒独立报价、篡改/跨租户/过期/改价；空闲复用与部分交付恢复 |
| 3 账户与账务 | 单 CNY 账户、真实期初分录、追加流水、稳定游标、余额一致核对；员工拒绝 | repair/recovery 的账务并发/分页/不可变测试与页面财务流水 |
| 4 当前阈值与两级异人 | 默认500000分，主管零付款，独立财务能力/额度/范围及当前身份复核 | 499999/500000/500001分；同一人换角色拒绝；批准缺失/过期/撤权零付款 |
| 5 配置与审计 | 独立默认身份；并发版本分配与审计同事务；过去时间拒绝、未来定时生效 | repair 的未来版本、edges 的并发分配与审计失败回滚 |
| 6 执行前复核及补审 | 提交快照不改；当前规则、报价、余额、库存、供应商、人员及批准链再次验证 | 800000→500000在途收紧追加财务；放宽保留；资格变化→重新报价 |
| 7 原子账务与幂等 | 订单、余额增量、分录、收据同供应方事务；唯一冲突回滚；退款独立键 | 并发不足额/超库存、账务冲突回滚、退款重放/部分退款/超退拒绝 |
| 8 未知与交付异常 | 原键对账先于新写入/补偿；已购事实保留；新旧申请关联；逐人交付 | 独立 worker 付款提交后被杀并重启，含取消/撤权/过期；绑定失败及零扣款续办 |
| 9 入职同链路整单 | P5 单人可信采购、多人父需求及原订单引用、原金额重验；保留 P6 回收 | completion 的 P5整单/多人引用/父财务撤权、实际MCP到期解绑；P5/P6回归 |
| 10 新制度与解释 | 新增2026.3，保留2026.1/2026.2；确定性制度来源进入审批解释与页面 | P7 policy测试；历史引用回归；当前4例与历史16例离线RAG评测 |

## 根因、变更文件与契约

低额基线实际失败记录为 `tmp/p7-baseline-20261101.xml`。安全诊断覆盖操作集合、契约摘要、请求/步骤、租户、报价/资源绑定、签字人、issued_at/expires_at、密文往返与供应方复核。当前代码已有 quote_bindings，不重复猜测其缺失。真实先行失败为供应方复核递归路径的 `procurement_service_identity_missing`，并另有覆盖工具动作时丢基础调度动作的问题。修复供应方复核路径、保留基础调度与获批工具白名单，不关闭任何摘要、签字、时间、身份或参数检查。最终逐字段诊断全部为真，未输出报价令牌、密文和凭据。

| 文件组 | 本次涉及的职责 |
|---|---|
| `core/procurement/{intake,supplier,policy,runtime,constraints,delivery,refunds,onboarding,evidence}.py` | 报价事实、规划、当前规则、范围/团队/重复采购约束、逐人交付、复用、退款与入职聚合、制度引用 |
| `apps/api/procurement.py` | 能力/目录/报价/人员/申请/修订/许可/退款/人工审核/账户/流水/阈值 API |
| `core/graph/{stages,onboarding_p5}.py`、`core/tools/{payload,stage_provider,execution,gateway,mcp_gateway}.py`、`core/jobs/service.py` | 确认关口与执行关口、真实批准链、受限授权、未知结果对账与重启恢复、MCP配置及脱敏协议记录 |
| `apps/mockcorp/{procurement,domain,store,service,compensation,mcp_server}.py` | 签名目录、原子库存/余额/分录/收据、退款、供应方当前批准复核；补偿按追加增量处理账务 |
| `core/access_lifecycle/runtime.py` | P6仅解绑原单个席位的到期关口；不扩展付款或退款权限 |
| `apps/web/src/{ProcurementPanel,ProcurementWorkspace,RequestForm}.vue` | 真实采购工作台、可信报价确认、各角色审批、结果/修订/退款、分页流水及规则历史；P5采购入口 |
| `policies/authz.rego`、`policies/authz_test.rego`、`tests/policies/procurement_test.rego` | 主管业务确认与独立财务付款职责区分，保持读取范围与禁止自批 |
| `migrations/versions/0027_procurement_integrity.py` | 真实期初余额、账务及规则 UPDATE/DELETE不可变触发器、关联修订及规则观察表 |
| `migrations/versions/0028_procurement_manual_reviews.py` | 不支持自动退款规则的真实负责人审核记录 |
| `data/policies/procurement-seat@2026.3.md`、ADR0036、ADR0035更正、使用说明、README | 新制度、契约、历史错误说明与实际操作；旧制度正文不变 |
| `eval/{p7_cases.json,run_rag_eval.py}`、`.github/workflows/ci.yml`、`docker-compose.yml` | 当前制度评测、历史默认评测兼容、镜像/供应方配置一致性 |
| `tests/test_p7_*.py`、`tests/p7_browser_acceptance.py`、`scripts/p7_browser_acceptance.mjs`、`apps/web/tests/procurement.test.ts` | 付款/交付/账务/恢复失败路径、真实页面及组件检查 |

完整 API 字段、授权和部署说明见 [采购办理说明](p7-procurement-usage.md)，关键契约见 [ADR0036](design-decisions/0036-p7-approval-chain-and-delivery.md)。0026及更早迁移没有回改。所有数据库验收均由验证脚本随机创建自有 `caseflow_verify_*`，完成 `head→base→head` 后测试并仅删除该自有库；没有对业务库执行降级。

## 精确执行命令与原始结果

下列命令在项目根目录执行；前端命令在 `apps/web` 执行。`.log/.xml` 原始输出保留在 `tmp/`。没有用 collect-only、skip、xfail 或历史报告代替本次通过。

```powershell
uv run python -m scripts.verify_integration tests/test_p7_procurement_integration.py tests/test_p7_binding_diagnostics.py tests/test_p7_repair_integration.py tests/test_p7_completion_integration.py tests/test_p7_recovery_integration.py tests/test_p7_edges_integration.py tests/test_p7_policy.py -q --tb=short --junitxml=tmp/p7-final-r3.xml *> tmp/p7-final-r3.log

uv run python -m scripts.verify_integration tests/test_stage_workflow_integration.py tests/test_p5_onboarding_integration.py tests/test_p5_hr_concurrency_integration.py tests/test_p5_onboarding_rollback_integration.py tests/test_p5_reconciled_effects_integration.py tests/test_p6_expiry_integration.py tests/test_p6_expiry_races_integration.py -q --tb=short --junitxml=tmp/p7-regression-a-final.xml *> tmp/p7-regression-a-final.log

uv run python -m scripts.verify_integration tests/test_p6_personnel_integration.py tests/test_p6_dual_scope_integration.py tests/test_p6_personnel_entry_authorization_integration.py tests/test_p6_personnel_replanning_integration.py tests/test_p6_role_change_integration.py tests/test_p6_role_confirmation_integration.py tests/test_p6_transfer_boundaries_integration.py -q --tb=short --junitxml=tmp/p7-regression-b.xml *> tmp/p7-regression-b.log

uv run python -m scripts.verify_integration tests/test_mockcorp_integration.py tests/test_mcp_asset_integration.py tests/test_mcp_asset_versions_integration.py tests/test_approval_integration.py tests/test_execution_integration.py tests/test_background_integration.py tests/test_authorization_closure_integration.py tests/test_access_lifecycle_integration.py tests/test_access_lifecycle_fence_integration.py tests/test_access_lifecycle_modes_integration.py -q --tb=short --junitxml=tmp/p7-regression-c.xml *> tmp/p7-regression-c.log

uv run python -m scripts.verify_integration tests/test_saga_integration.py tests/test_execution_integration.py tests/test_mockcorp_integration.py tests/test_mcp_asset_integration.py::test_mcp_profile_actual_api_inventory_and_preview -q --tb=short --junitxml=tmp/p7-regression-d.xml *> tmp/p7-regression-d.log

uv run python -m scripts.verify_integration tests/test_mcp_asset_versions_integration.py::test_legacy_saga_seat_compensation_remains_receipt_bound -q --tb=short --junitxml=tmp/p7-legacy-saga-final.xml *> tmp/p7-legacy-saga-final.log

uv run python -m scripts.verify_integration tests/p7_browser_acceptance.py -q --tb=short --junitxml=tmp/p7-browser-protocol-final.xml *> tmp/p7-browser-protocol-final.log

uv run python -m scripts.verify_integration tests/test_p7_binding_diagnostics.py -q -s --tb=short --junitxml=tmp/p7-binding-final.xml *> tmp/p7-binding-final.log

uv run pytest -m 'not integration' -q --tb=short --junitxml=tmp/p7-unit-final-r2.xml *> tmp/p7-unit-final-r2.log
uv run ruff check . *> tmp/p7-lint-final.log
uv run ruff format --check . *> tmp/p7-format-final.log
& "$env:LOCALAPPDATA/Programs/opa/opa.exe" test policies tests/policies *> tmp/p7-opa-final.log
docker compose config --quiet *> tmp/p7-compose-final.log
git -c core.whitespace=cr-at-eol diff --check

$env:PYTHONIOENCODING='utf-8'
uv run python -m eval.run_rag_eval --cases eval/p7_cases.json --json tmp/p7-rag-current-final.json *> tmp/p7-rag-current-final.log
uv run python -m eval.run_rag_eval --json tmp/p7-rag-historical-final.json *> tmp/p7-rag-historical-final.log

# 工作目录 apps/web
npm test -- --run *> ../../tmp/p7-web-tests-r3.log
npm run build *> ../../tmp/p7-web-build-r5.log
```

| 批次 | 实际结果 |
|---|---|
| P7完整r3，含部分交付恢复 | 62 passed，523.07秒；无skip/xfail；r2亦61 passed，549.18秒 |
| 回归A：P2/P5/P6到期及并发 | 74 passed，1005.92秒 |
| 回归B：P6人员/双范围/转岗/接收/重规划 | 42 passed，1841.90秒 |
| 回归C：供应方/MCP/共享审批执行/任务/生命周期 | 完整134项：133 passed / 1 failed，3285.68秒；失败为旧进程导入的Saga账务CAS，下行HTTP/MCP目标重跑2 passed补齐；原批次保留失败 |
| 回归D：Saga/执行/供应方/MCP真实API读取 | 36 passed，139.91秒 |
| 旧Saga原收据限定席位补偿，HTTP及MCP | 2 passed，56.98秒 |
| 脱敏绑定诊断 | 1 passed，10.37秒；逐字段全部一致 |
| 全部非集成单测 | 542 passed，503 deselected，144.04秒；503为明确排除的集成集合，不计通过 |
| 前端组件 | 14 files / 77 tests passed，7.02秒 |
| 前端生产构建 | 通过，见 `tmp/p7-web-build-r5.log` |
| OPA | 73/73通过 |
| Ruff检查/格式 | All checks passed / 388 files already formatted |
| Compose配置检查 | 通过；未部署业务环境 |
| 当前制度RAG | 4例，Recall/MRR/Top1均1.0 |
| 历史RAG | 16例，Recall1.0、MRR0.8125、Top1 0.6875、版本冲突判定1.0 |
| 真实页面与MCP协议 | 新批次1 passed，165.57秒；旧页面批次亦1 passed，160.87秒 |

回归分组有重叠，不把各批数字简单相加当成独立用例数。C进程于13:22启动，仍持有修复前的 `apps.mockcorp.compensation`；其唯一失败是 `test_legacy_saga_seat_compensation_remains_receipt_bound[http]` 的 `KeyError: ledger`。修复后 D36项及 HTTP/MCP原收据限定补偿2项通过。按JUnit的classname和参数化用例名计算，C的133成功项加目标重跑覆盖全部134项，无遗漏；原C不能称为134项全绿。A/B/C/D及目标重跑的去重回归并集为263项，263项均有成功执行记录，缺失0项。覆盖结果见 `tmp/p7-regression-coverage.json`。所有批次均无 `-x`，没有把提前中断批次写成全量通过。

`tmp/p7-source-sha256.json`保存30个关键源文件、迁移、测试、制度与本报告的最终SHA256，供对照本地运行成果；它不是对接手前后改动归属的判断。

## 真实页面及 MCP 传输证据

已有页面证据目录 `tmp/p5-browser/p7-6183e48651/`：15次实际 Edge 操作的页面截图和网络请求、API/worker重启日志、`verification.json`。没有拦截或替换业务响应。低额5500分、高额999800分；高额主管确认后业务状态零变化，重启API/worker后财务批准交付。第三笔519800分已购未分配，由页面申请、主管与独立财务批准退款；最终3订单、3席位、1退款、余额8994700分，与账务唯一增量对应。

最新通过批次目录 `tmp/p5-browser/p7-32b018fcf8/`，已再次视觉检查财务审批页面截图。其 `verification.json` 和 `worker*.log` 包含实际 stdio 子进程返回后的协议记录：`mcp_initialized server=caseflow-mockcorp protocol=2025-11-25`、`mcp_tools_listed count=24`，及 `money.create_order`、`money.bind_seat`、`money.refund` 的 `mcp_tool_completed ... status=201`。只含服务名/协议版本/工具名/状态，无凭据、密文、报价或工具参数。浏览器用例强制核对上述真实响应，不以HTTP/ASGI日志充当MCP证据。业务事实仍为3订单、3席位、1退款、余额8994700分。

## 可重复成功与关键失败场景

| 场景 | 应核对的事实 |
|---|---|
| 499999/500000/500001分 | 正确一关/两关；主管首关零副作用；付款及席位唯一；余额与流水一致 |
| 阈值800000→500000，在途申请处于两者之间 | 旧授权停止，新增财务；提交规则快照保留，当前规则观察持久；恢复/放宽不跳关 |
| 同秒两份独立报价/相同申请重试 | 独立报价不同ID；相同业务键返回原申请与原效果 |
| 跨租户、篡改、商品/目录/价格/有效期变化 | 拒绝或明确需重新确认；原申请关联新版本，旧计划/收据不变 |
| 并发超库存或余额不足 | 无超卖、无负余额；失败订单/收据不产生成功资金效果，剩余额与分录相符 |
| 多行部分完成 | 只校验尚未付款范围余额/报价/容量；原已付订单过期不重购 |
| 首人交付成功、次人失败 | `partially_delivered`保留原席位，原订单剩余许可续办，零第二次扣款 |
| 供应方已提交后worker被杀 | 新进程先查原键；最终一订单/一扣款/一流水；取消/撤权/过期后不再绑定 |
| 退款同键重放/不同键部分退及超退 | 同键一次追加、累计不超原付款；已开通或规则不支持进入有负责人的人工审核，无虚构回账 |
| P5多人父需求及父批准撤权 | 父整单一次付款；各P5只绑定原订单；父财务撤权不得继续分配 |
| P6临时许可到期 | 实际MCP解绑原单个席位；其他人/账号/代码权限/余额及原订单事实保留 |
| 账务冲突及UPDATE/DELETE | 唯一冲突使订单/余额/收据一并回滚；数据库拒绝更改/删除分录 |

重跑完整命令可重建隔离环境及合成人员/目录，不依赖残留业务数据。精确业务断言见相应测试，不只检查HTTP200。

## 保留的失败及替身边界

- 原始低额失败、诊断、`tmp/p7-final-r1.log/xml`（5 failed / 56 passed）及 `tmp/p7-unit-final.log/xml`（2 failed / 540 passed）均保留。修复包括审批gate选择/真实请求字段/配置持有者一致性、Saga将追加账务误当资源做CAS、制度原章节定位；没有降低业务断言。到期调试批次也保留。
- 真实系统：PostgreSQL及迁移、OPA Rego、Redis、FastAPI、持久checkpoint/执行日志、独立worker与实际MCP SDK子进程、实际Edge页面。生产型MockCorp供应方是本任务要求的本地系统，非真实付费SaaS。
- 合成输入/故障注入：测试人员与目录、确定时钟、目录改价/失效、供应方故障、丢响应、提交后杀进程、撤权与到期故障。不会伪造成功订单、资金收据或批准；夹具通过既有组织/资产API和供应方事务建立事实。单独数据库时间故障用于验证过期，不绕过业务造成功状态。
- 大部分采购API集成用ASGI入站及真实HTTP client对本地供应方应用验证；实际MCP传输另由重启/到期/浏览器用例验证。旧W7/W8回归中的policy/gateway适配器按原夹具为替身，不能当当前生产付款授权证明。前端组件用mock fetch；真实页面批次不mock业务响应。
- RAG是确定性离线检索及真实条款引用检查，没有调用LLM或付费供应商；不声称真实模型效果。LLM未用于裁决角色、价格、余额、审批或执行授权。

## 兼容性、边界与下一阶段依赖

1. 历史隐式 `procurement-threshold@1` 按原申请阈值快照解释；新默认独立标识，发布整数版本不改号。历史报价/收据不重签；新增固定期限条款改变新目录版本，在途未付款旧报价需重新确认。
2. 旧W7已批准计划按原受限契约及原键恢复；新申请不能提交客户端单价绕开可信报价。旧采购、许可缺少续费事实时保持unknown，不推断为零；新MockCorp目录是365天固定预付、不续费，投影只信原供应方收据。
3. 本期单租户单CNY公司账户；费用部门是归属，不代表部门预算或多账户管理；无冻结机制，可用余额等于余额。退款不归还可购库存，避免将已发生采购容量当作未曾售出。
4. 不支持的退款规则保留有授权负责人的人工审核，后续供应商处理须追加真实证据；本期无直接人工入账按钮。第三方真实SaaS、远程MCP和生产部署未验收。
5. Compose配置已验证，业务环境尚未升级迁移。发布应同步API、worker、供应方、OPA、新制度及RAG索引，配置合法组织/使用人映射和合格异人财务；只更新页面不足以交付。
6. P8没有实施。本地MockCorp范围内无剩余P7验收阻塞；生产环境升级、组织配置、外部索引重建与真实供应商接入属于部署/后续依赖，不能由本地通过代替。未经用户指定，不继续开发下一阶段。
