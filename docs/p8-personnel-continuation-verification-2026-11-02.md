# P8 人员补正延续与撤权竞态补充验证

日期：2026-11-02。接续 [P8 收尾报告](p8-closeout-verification-2026-11-02.md)，保留此前报告与失败原件。本报告不替代 P7 已通过基线，也不宣称 P8 已完成；没有开展 P9 或生产上线。

## 本次解决的问题及契约

1. 离职、转岗在已停止执行后，可由独立且有目标范围权限的 HR 在人员页退回补正。原申请人提交同一人员、同一业务类型的新版本；已执行转岗还绑定原目标部门及岗位。新版本重新经过 HR、接收/交接及必要部门和执行关口批准。原版本保留，新版本通过既有 `parent_execution_id` 和 P4 收据证明只办理剩余范围。
2. 原执行结果未知时，停止任务只按原键恢复收据。真实供应方已经授予权限而本地响应丢失的测试证明：先找到原收据，再完成目录事实；没有再创建授权。补正与旧 replan 互斥；同一来源最多一个后继；相同键恢复原结果，异键并发仅一个成功。
3. 详情分别显示本次效果与 `execution.retained_effects`。转岗后读取没有 HR 确认的历史被替代版本不再返回 500。部分完成明确显示未完成事项及跟进人，不能把许可证待处置解释为全部完成。
4. 当服务器可读列表移除人员对象，页面立即清理详情、动作与待回填目标，并使在途详情响应失效。覆盖已展示详情和第一次选择尚未返回两种竞态。对象范围撤销不误当整会话停用；旧 200 响应晚到也不能复活对象。

状态路径为：原执行 stopped → 独立 HR 登记补正、原人员版本 superseded → 原申请人提交唯一子版本 waiting_hr → 新审核/盘点/接收/关口 → 收据证明的剩余执行。若原键对账证明全部外部效果已发生，可只完成剩余目录确认，不伪造新的执行收据。

复用迁移 0025 的父执行字段与本轮已有迁移 0031 的补正记录；本次延续没有新增迁移，没有修改旧迁移、计划、input_hash、执行键、收据或账务。ADR0040 先补充上述契约，再实现。权限仍来自现行 OPA 和组织范围，未扩大财务角色。

## 文件

| 文件 | 增量 |
|---|---|
| `core/graph/corrections.py` | 已停止人员补正、原执行锁/后继互斥、目标约束、按精确 correction id 返回多代记录 |
| `core/access_lifecycle/personnel.py` | 复用父执行剩余规划、阻止旧 replan 竞争、历史 HR 空值兼容、原收据效果投影 |
| `core/access_lifecycle/presentation.py` | 独立目标范围的 `return_correction` 动作 |
| `apps/web/src/PersonnelPanel.vue` | 消费动作投影、列表撤权使迟到详情失效、原效果展示、部分完成与移动文字对比度 |
| `tests/test_p8_corrections_integration.py` | 已执行/未知效果、两代补正及并发唯一后继回归 |
| `tests/p8_browser_acceptance.py`、`scripts/p6_browser_acceptance.mjs` | 完整人员补正执行、部分完成移动页、真实对象撤权与迟到响应 |
| `tests/p8_response_barrier.py` | 仅隔离验证库可用的真实响应延迟屏障；不更改响应 |
| `apps/web/tests/personnel.test.ts`、`tests/fixtures/personnel-waiting-hr.json` | 真实脱敏响应 fixture、受控 Promise/时钟竞态单测（fixture 位于 apps/web/tests 下） |
| `docs/design-decisions/0040-p8-scoped-actions-and-corrections.md`、`docs/workspace-usage.md` | 契约及办理边界 |

`scripts/p7_browser_acceptance.mjs` 只补格式化既有修改，未削弱业务断言。完整此前 P8 文件清单仍见收尾报告；工作区有大量此前未提交成果，未将它们误称为本次新增。

## 原失败及修复后结果

所有文件名下述省略 `tmp/` 和 `-20261102.log/xml`；原始文件均保留。未使用 skip/xfail、替换身份或降低断言。

| 批次 | 实际结果与含义 |
|---|---|
| `p8-correction-full-chain-first` | 1通过1失败，266.11s；转岗历史版本 HR confirmation 为 null 导致500，已修复 |
| `p8-correction-scope-second` | 1通过1失败，170.11s；历史读取通过，真实撤权后的挂起详情未清空，已修复 |
| `p8-scope-late-third` | 1通过，25.58s；完整真实响应延迟及撤权通过 |
| `p8-scope-late-final` | 1通过，22.81s；增加首次待返回详情代次保护后的页面复验 |
| `p8-personnel-residual-first` | 13通过，286.42s；人员补正和已有P6重规划 |
| `p8-personnel-residual-second` | **24通过1失败**，1016.23s；11项补正均通过。receiver用例在建立来源的真实HTTP请求返回503 `identity_directory_unavailable`，未进入其接收人变更断言 |
| `p8-transfer-receiver-isolation` | 1通过，50.83s；没有修改测试或放宽身份检查；不能据此抹去上项失败 |
| `p8-personnel-correction-generations` | 2通过，5.96s；异键并发唯一后继及二代补正精确重放 |
| `p8-personnel-contract-regression` | 39通过，652.11s；P6人员/转岗/确认，P8接口及策略 |
| `p8-personnel-pages-final` | 3通过，492.67s；部分离职补正、完整离职补正、完整转岗补正，均走到实际收据 |
| `p8-partial-personnel-page-latest` | 1通过，154.84s；最新构建部分离职移动页，2项原效果+3项新效果，无资金变化 |

503的原始异常类型在HTTP层被安全映射，当前输出不足以确认是连接超时、连接数量还是其他数据库错误。相关文件还进行串行全量复验，结果追加于文末；不在未查明时把它定性为产品缺陷已解决或纯环境偶发。

前端 `p8-closeout-web-nineteenth-20261102.log`：19文件、106通过；`p8-closeout-types-fourteenth-20261102.log` 类型检查通过；`p8-closeout-build-twelfth-20261102.log` 构建通过。构建产物 JS `index-CdOayEcs.js`、CSS `index-DhtOGKb3.css`，最新移动页实际使用此构建。之后只有 PersonnelPanel 的 Prettier 格式变化。

原探针 `p8-closeout-probes-eighth-20261102.log/xml`：11通过（原10个失败目标加退出对照）；原探针未削弱。OPA `p8-closeout-opa-seventh-20261102.log`：73/73。Ruff `p8-closeout-lint-thirteenth-20261102.log` / `format-thirteenth`：通过、423文件格式通过。Prettier第十三次发现 PersonnelPanel 格式问题，原失败保留；格式化后第十四次检查通过。

附加 `git diff --check` 默认检查返回1，报告已有CRLF行末为trailing whitespace，原输出保存为 `tmp/p8-continuation-diff-check-default-20261102.log`。仅在命令层声明Windows行尾的 `git -c core.whitespace=cr-at-eol diff --check` 返回0（`p8-continuation-diff-check-crlf-20261102.log`）；没有修改Git配置或批量转换工作区行尾。此检查仅覆盖Git已跟踪差异，不能代替未跟踪文件的Ruff/Prettier检查。

## 新页面证据与真实/替身边界

- 完整离职补正：`tmp/p5-browser/p8-offboarding-correction-executed-5c47f17bd5/verification.json`，新HR及交接批准后5项效果。
- 完整转岗补正：`tmp/p5-browser/p8-role_change-correction-executed-2489e5d225/verification.json`，重新双部门确认及执行，3项效果；原历史版本仍可读。
- 最新部分离职移动页：`tmp/p5-browser/p8-partial-offboarding-correction-da7dee9750/verification.json`、`p6-14-observe-hr/page.png`。实际查看截图，列表文字可读，部分状态、负责人、原效果与本次效果分别展示，表格在容器内滚动。
- 真实对象撤权：最终 `tmp/p5-browser/p8-scope-late-response-cdd765ba6b/verification.json`（此前通过目录 `p8-scope-late-response-50f6a6c151` 也保留）。撤销HR所辖部门关系后真实详情403、身份200；屏障释放的是此前真实授权完成的200响应，captured/sent的body SHA256均为 `667c972501bc67429311c6769dbe9e7bc6170417fa7e258e3a4dc3128102db9f`。界面清理且迟到响应不回填。

最新移动场景原人员申请 `057d264b-5f47-51eb-be12-c1aad0620969`、原执行 `19fb93d8-eb0e-5382-8e74-80de87ba7d35`；补正记录 `130fa862-2ab6-5918-8b44-40a4db061f66`；子申请 `65f9baea-d3fe-5f22-a833-bd2e38b857c6`、新执行 `e1d18341-305b-54d6-a0ae-0b958d687502`。这些ID来自本次verification.json，属于已清理隔离库的证据，不是可在业务库继续操作的对象。最终撤权截图 `p6-00-scope_late-hr/page.png` 也已实际查看：列表/详情均清除，HR仍显示已登录，页面明确说明范围撤销。

真实页面用 Edge、真实HTTP API、随机隔离PostgreSQL、OPA、独立worker及MockCorp。供应方写调用经真实MCP stdio；对应worker日志含 initialized、tools_listed、tool_completed。MockCorp是本地合成企业/供应方，并非付费SaaS；受控断响应、时钟及进程退出为明确故障注入。单元组件的受控Promise使用API替身，只证明UI竞态。响应屏障只延迟真实字节，未使用route.fulfill或替换业务响应。部分集成通过ASGI调用真实应用，不能当作MCP传输证明。

数据库批次全部使用 `scripts.verify_integration` 创建随机自有 `caseflow_verify_*`，执行head→base→head，并清理该批自有库；各日志有迁移及删除记录。未访问业务数据库。

## 可重复命令

根目录PowerShell，文件名使用本次实际原始名称；再次运行应换新后缀以保留原件：

```powershell
$env:PATH="$env:LOCALAPPDATA\Programs\opa;$env:PATH"
uv run python -m scripts.verify_integration tests/test_p8_corrections_integration.py tests/test_p6_transfer_boundaries_integration.py tests/test_p6_personnel_entry_authorization_integration.py -v --tb=short --junitxml=tmp/p8-personnel-residual-second-20261102.xml *> tmp/p8-personnel-residual-second-20261102.log
uv run python -m scripts.verify_integration tests/test_p6_personnel_integration.py tests/test_p6_role_change_integration.py tests/test_p6_role_confirmation_integration.py tests/test_p8_workspace_integration.py tests/test_p8_workspace_policy.py -v --tb=short --junitxml=tmp/p8-personnel-contract-regression-20261102.xml *> tmp/p8-personnel-contract-regression-20261102.log
uv run python -m scripts.verify_integration tests/test_p6_transfer_boundaries_integration.py -v --tb=short --junitxml=tmp/p8-transfer-boundaries-serial-20261102.xml *> tmp/p8-transfer-boundaries-serial-20261102.log
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py::test_real_page_partial_offboarding_correction_preserves_handover -v --tb=short --junitxml=tmp/p8-partial-personnel-page-latest-20261102.xml *> tmp/p8-partial-personnel-page-latest-20261102.log
```

其他已执行命令，根目录：

```powershell
uv run ruff check . *> tmp/p8-closeout-lint-thirteenth-20261102.log
uv run ruff format --check . *> tmp/p8-closeout-format-thirteenth-20261102.log
& "$env:LOCALAPPDATA\Programs\opa\opa.exe" test policies tests/policies *> tmp/p8-closeout-opa-seventh-20261102.log
```

`apps/web`目录：

```powershell
npm test -- --run *> ../../tmp/p8-closeout-web-nineteenth-20261102.log
npx vue-tsc --noEmit *> ../../tmp/p8-closeout-types-fourteenth-20261102.log
npm run build *> ../../tmp/p8-closeout-build-twelfth-20261102.log
npx vitest run --config ../../docs/review_probes/p8_vitest_20261102.config.ts --reporter=default --reporter=junit --outputFile.junit=../../tmp/p8-closeout-probes-eighth-20261102.xml *> ../../tmp/p8-closeout-probes-eighth-20261102.log
npx prettier --check src tests ../../scripts/p5_browser_acceptance.mjs ../../scripts/p6_browser_acceptance.mjs ../../scripts/p7_browser_acceptance.mjs *> ../../tmp/p8-closeout-prettier-fourteenth-20261102.log
```

tests目录不显式加载 `-p tests.conftest`。没有把收集测试或旧P7记录计为本次通过。

## 原八项更新矩阵及剩余阻塞

| 原项 | 当前证据 / 未完成范围 |
|---|---|
| 1 四业务同类型输入 | 原四业务页面及自然语言证据保留；本次将离职/转岗补正从等待HR补齐到真实执行收据 |
| 2 服务端能力与职责 | 原schema及范围测试、本次39项回归；return_correction由后端目标范围判定，不扩大角色 |
| 3 时间线/DAG/批准解释 | 原11项探针持续通过，保留原效果；通用业务字段前后值与异常持久责任指派仍不完整 |
| 4 交接/采购事实 | 四系统完整性、收据/账务/订单事实；保留待处置许可证，不标虚假全量完成 |
| 5 自动更新和撤权 | 新真实浏览器证明范围撤销+挂起真实200响应释放不能回填；首次未返回详情有受控Promise测试 |
| 6 受限技术视图 | 原Trace授权/缓存回归保留，业务人员效果与遗留事项已有中文；部分字段仍为历史资源标识 |
| 7 真实补正及处置 | 已停止离职/转岗可按原收据完成剩余范围；**P5入职和独立采购已有/未知效果后的通用补正仍安全拒绝，尚未实现剩余差异确认/执行**。通用审批详情的人员退回仍未统一路由到人员补正延续 |
| 8 桌面/移动与错误 | 106组件、类型/构建、最新真实移动页；仍需补齐上述缺口的完整页面链路 |

因此P8未完成。剩余的是实现与验收缺口，并非需要新许可或依赖全部不可用。不得把安全拒绝记为补正成功；不得以修改ADR或本表削减原验收。此前“全部通过”只能指明确列出的测试批次，不代表原P8八项交付完成。

## 已完成批次的最终核对

`tmp/p8-transfer-boundaries-serial-20261102.log/xml` **9通过、0失败、0跳过，559.35s**。原接收人变更反例与本文件其他8项完整串行运行，无 `-x` 中断；迁移和自有库清理完成。原批次的503仍是保留的失败事实，根因未从当前安全HTTP输出中确定；通过串行重跑证明同一业务断言当前可以通过，不把它归零或删除。

新清单 `tmp/p8-personnel-continuation-evidence-20261102.json` 引用原清单的SHA256，逐例列出26个已完成pytest批次及各XML SHA256。按测试class/name去重，**496项最新结果通过，0未复验失败，0skip**；保留17条历史失败记录。并集包含本次之前同一P8修复过程已实际运行的明确批次，不是把项目旧报告当作本次运行；也不是全仓套件或原P8全部功能验收。组件106与docs探针11单列，不混入496。

本次后续没有新增数据库迁移；整个P8修复已追加0031并在每个数据库批次实际head→base→head。真实API/PostgreSQL/OPA/worker/MockCorp可用；既有未提交/未跟踪成果、原失败日志和旧报告保留，没有reset/clean。**最终仍不宣布P8完成**：通用已发生效果补正及矩阵所列展示/衔接缺口仍需实现和验证。
