# AGENTS.md

本文件是本仓库对 AI 代理的工作约定。来源：用户 2026-11-07 的指令，以及 `docs/` 内已批准规格
（`CaseFlow双界面Agent改造方案与分阶段执行提示词-2026-11-05.md`、
`CaseFlow工作台与角色权限重设计-v2-2026-11-05.md`、各阶段 verification 报告与 ADR）。

冲突优先级：**用户当次明确指令 > 已批准规格与业务事实 > 本文件 > 代理个人偏好**。

## Agent skills

T13–T17 开工先确认[本地回归范围](README.md#本地集成回归范围)；涉及采购草稿资格或跨单指代时，查[采购测试与审查指引](docs/agents/procurement-testing.md)。

### Issue tracker

CaseFlow 使用 GitHub Issues 跟踪任务；发布前遵循[工单规则](docs/agents/issue-tracker.md)。

### Triage labels

工单分类使用五个默认标签，含义见[标签对照表](docs/agents/triage-labels.md)。

### Domain docs

全仓共用一份术语表，架构决策沿用现有目录，见[领域文档约定](docs/agents/domain.md)。

---

## 0. 底线

1. 这是**增量实现**，不是重搭演示项目；先读现状再动手。
2. 先确认阶段再开工。用户未指定阶段时**提问**，不擅自挑阶段，也不把多阶段混成一次不可审查的改动。
3. 无用户明确要求：不新建聊天、不向他人/其他 Team 成员发消息。
4. 失败就写失败；实现难点不构成降低验收标准的理由；不许用"已转人工""预期内"掩盖未完成。

---

## 1. 工作目录与工作区状态

- 目录：`D:\AI item\caseflow`，Git 分支 `main`，本地领先 `origin/main` 若干提交。
- 工作区长期存在大量未提交/未跟踪成果（2026-11-07 实测约 454 条）。**禁止** `git reset`、`git clean`、
  `git checkout -- .`、`git stash` 等任何丢弃操作；需要时只追加新改动。
- 证据与临时产物放 `tmp/`，报告放 `docs/`；不要往 `migrations/`、`policies/`、已发布的 `data/` 夹具里塞生成物。
- 仓库文本是 UTF-8。PowerShell `Get-Content` 在默认代码页下会把中文显示成乱码；
  读文件用 UTF-8 感知的读取工具，写文件用整文件写入/精确替换，不要用 shell 重定向改写源码。

## 2. 不可改动物

不得为了"刷绿"修改：**历史迁移（0001–0034）**、计划摘要、签字/审批快照、幂等键、收据、
账务流水、审计事件、已发布制度（`policies/*.rego` 既有语义与已入库 policy chunks）。

数据结构需要变化时：

1. 先确认当前 head：`alembic heads`（2026-11-07 实测 `0034_onboarding_batches`；**不能假定仍是 0031**）。
2. 只**新增**迁移；不改旧迁移，也不改旧迁移在既有库里的语义。
3. 旧 schema 的持久数据恢复要求重新查证；不静默改写旧业务方案，只写 additive 投影或明确"需重新查证"。

## 3. 复用既有链路

- 共用原 P2 / P5 / P6 / P7 / P8 的流程、权限、金额与恢复规则。
- 助手（assistant）**不得直连未授权的写接口**；一律经原 API → OPA → 原执行器。
- 不重写整个执行器。新能力用 additive 投影 / 契约扩展，保持原 API 路径、请求体、D2 确认提交、
  幂等键与对账语义不变。
- 审批、签字、唯一收据、原键对账仍由服务端原链路保证，不因新增界面而旁路。

## 4. 数据库验证（硬规则）

- 只用 `python -m scripts.verify_integration [pytest 参数]`：随机建自有 `caseflow_verify_*` →
  `head→base→head` → 跑 pytest → **只 DROP 本库**。
- 禁止对演示库/业务库执行 `downgrade base`。
- 批次异常退出留下的自有库，只按该批次日志里的库名单独清理并留证；不做广泛扫描或批量删除。
- 本机栈：postgres `127.0.0.1:15432`、redis `127.0.0.1:16379`、opa `127.0.0.1:8181`
  （容器内 API 用 `http://opa:8181`）、api `8000`。
- 改完 `policies/*.rego` 必须 `docker compose restart opa`，否则运行中的 OPA 仍是旧策略。

## 5. 测试与证据（硬规则）

- 不得 skip / xfail、不得删用例、不得把 blocked 改成期望成功、不得把 `collect-only` 当通过、
  不得把 `-x` 中断的批次记成完整通过。
- 每次失败与复验都保留**原始日志**；新一次运行用**新名称**，不覆盖旧证据。
- 报告：`docs/<阶段>-verification-<YYYY-MM-DD>.md`；机器可读清单：
  `docs/<阶段>-verification-selections-<YYYY-MM-DD>.json`（实际命令、exit code、证据路径、SHA256、
  真实/替身边界）；原始日志：`tmp/<阶段>-<YYYYMMDD>/`。
- 报告固定结构：用户问题与可用流程 / 修改与契约 / 复现-失败-复验（含退出码）/ 页面或 MCP 证据 /
  真实与替身边界 / 兼容与可重复场景 / 未完成项与下一阶段依赖。
- 组间存在覆盖重叠时，**不要**把各组数字累加成"唯一用例总数"。

## 6. 确定性测试与真实模型

- 当前 D5 授权与预算（2026-11-08 final）：用户持续授权且取消任务总调用次数限制，并明确将同一原台账累计上限从 USD 0.12 追加到 USD 0.30。迁移使用原锁、原子写入及 cap_changes 审计，保留所有历史与失败预留。单轮 USD 0.06 及应用 3 次模型/6 次工具/900 输出 token 限制保持。最终 34 calls、累计预留 USD 0.16437570、剩余 USD 0.13562430；四个最终真实场景全部通过后已停止额外收费调用。原台账仍为 tmp/d5-20261106-153455/model-call-budget.json，不挪用 D3/D4。旧 23 calls / USD 0.10801980、旧次数或余额不足描述均为历史状态。

- 当前D3授权与验收（2026-11-07 r5）：用户已明确取消续办调用次数上限，不再逐批索取次数批准；
  费用上限仍保留，r4与本次续办累计预留不得超过USD0.12，单轮USD0.06，旧账本不得重置。
  r5第一批两例真实模型均通过，当前D3两分支验收已关闭，不再额外重复调用。
  以下r2/r3/r4状态和有限次数约束为当时历史记录，不得误当成当前D3仍未通过或仍需逐批批准。

- 确定性测试显式设 `PLANNING_PROVIDERS=[]`，或使用已声明的测试替身；替身模式下页面必须明确标注
  "模型替身验证"，不能让读者误以为是真实模型。
- 真实模型评测独立批次、独立账本、有调用上限、可中断；不打印密钥，不把密钥写进文档、代码、
  命令日志或浏览器。
- **规则回退或结构化替身的结果不算模型通过**；工程修复与真实模型验收分别判定、分别报告。
- 没有用户明确批准的调用预算时：先提交小样本方案（场景数、调用次数上限、单轮与总额上限），
  等批准后再调用；不无限调用、不换 ID 绕过旧额度、不重置旧账本。
- 已知额度状态（2026-11-07 r2）：D3 批次已批准并执行完毕（ID `d3-approved-20261107-6calls`，`calls=6`、
  `reserved_usd=0.02583030`，同 ID 不可再启动、失败不退款）；结果 1 passed / 1 failed，真实模型验收未通过，
  复验需新批准 ID。D5 账本 `calls=5`、`reserved_usd=0.01790100`，仅剩 1 次。

## 7. 配置与密钥

- 模型 endpoint / model / provider 从现有配置读取（`.env` → `apps/api/settings.py`），
  不复写到文档、代码或命令历史。
- 报告与日志里只写配置 key 名（例如某项 key 是否存在），**不写值**。
- 配置不足时只向用户索取：服务商、模型名、本机安全配置方式；**不要让用户在聊天里粘贴密钥**。

## 8. 浏览器与 MCP 验收

- 真实浏览器验收不拦截、不替换业务响应；PostgreSQL、OPA、API、worker、MockCorp 供应方真实参与。
- 只有 MCP `initialize` / `list_tools` / `call_tool` 的真实事件才算 MCP 证据；HTTP/ASGI 调用单独归类，
  不冒充 MCP。
- 每个页面场景目录至少保留：桌面截图、移动截图、`network-and-result.json`、`stdout/stderr`；
  父目录保留 API / worker / 供应商的启动与重启日志。
- 页面断言优先"零业务写入 / 零提交 / 调用次数不变 / 供应方业务快照未变"，不要用拦截响应制造通过。

## 9. 视觉目标（v2）

- 卡片内边距：桌面 24px / 移动 16px；正文约 15px。
- 详情双栏；状态分层（事项 / 真实状态 / 关口 / 下一动作）；字段**按业务类型**组织
  （采购详情不得显示入职字段）。
- 明确区分"无权（403）"与"未知值 / 未提供"；不可用操作不显示为可点击。
- 视觉问题不靠扩大权限解决；前端改完要过 `vue-tsc` + `vite build`，并做真实页面验收。

## 10. 阶段交付格式

每次交付必须写清：

1. 解决的用户问题与**实际可用流程**；
2. 修改文件、数据库迁移、策略与 API 契约（含兼容边界）；
3. 实际运行的验证命令与退出结果，明确哪些用了替身；
4. 一组**可重复**成功场景 + 关键失败场景；
5. 未完成项、真实/替身边界、遗留阻塞、下一阶段是否具备条件。

---

## 11. 常用命令

```powershell
# 迁移 head（先确认再加迁移）
.\.venv\Scripts\python.exe -m alembic heads

# 隔离数据库批次（随机 caseflow_verify_*，head→base→head，只删本库）
.\.venv\Scripts\python.exe -m scripts.verify_integration -m integration -q --tb=short
.\.venv\Scripts\python.exe -m scripts.verify_integration tests/test_x.py -v

# 无 DB 单测 / 静态检查（CI 同款）
.\.venv\Scripts\python.exe -m pytest -m "not integration" -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .

# 本地栈
docker compose up -d                                    # postgres / redis / opa
docker compose --profile app up -d --build              # api / worker / mockcorp
uv run uvicorn apps.api.main:app --reload --port 8000

# 策略
opa fmt --diff --fail policies tests/policies
opa test policies tests/policies -v

# 浏览器验收（真实 API/worker/供应商需已启动）
node scripts/<stage>_browser_acceptance.mjs
node apps/web/scripts/check-*.mjs

# 前端
cd apps/web; npm test; npm run build                    # vitest / vue-tsc + vite
```

环境注意：

- **`uv run` 在 DSH workspace-write 沙箱里可能失败**（`Could not acquire lock ... uv\cache\.lock 拒绝访问`，
  缓存目录在工作区外）。遇到时改用工作区内的 `.venv\Scripts\python.exe -m ...`，
  或对**同一命令**一次性升级权限后重试，不要绕道改路径。
- `docker` 走 Windows npipe，同样可能被沙箱拒绝；按"同一命令 + 一次升级"处理。
- 本机 PATH 未找到 `opa` 可执行文件（2026-11-07 实测）；跑策略测试时须记录用的是哪个二进制/容器，
  不能用"跳过"代替。
- 前端产物在 `apps/web/dist/`；页面脚本依赖真实服务已启动，不能靠 mock 服务「视同」通过。

## 12. 当前阶段状态（每次阶段收尾更新）

- **当前结论（2026-11-09 D8）**：D8 **通过**，具备进入 D9“真实模型评测与跨界面业务验收”的条件，本次未启动 D9。复用原事件、D2 会话/确认、D7 业务投影、P7 原键核对、P8 剩余补正及原 worker；新增私有解释缓存，不另建业务状态系统。游标排序/去重/恢复/授权、真实接单响应丢失、部分交付零元后继、API/worker 重启、双标签、撤权迟到响应、取消/过期及私聊分离均有最终运行源码证据。最终页面整组 9 passed / 1 failed，目录读取 503 原件保留；先零收费定向恢复/自然过期 2/2，再真实模型未知恢复 1/1，另一真实模型部分交付成功子例同最终运行源码适用，不宣称十例整组一次全绿。API22、模型关闭到期审计1、Python745、前端176、OPA73/73、类型/构建及相关静态检查通过；91/23/57回归按模块适用性引用，重叠不累计。旧全仓 lint12 项及目录/页面时序间歇风险仍在，503底层原因未证实永久修复。独立 D8 台账累计8次，预留USD0.02543670/0.30，剩余USD0.27456330，usage估算USD0.0057648，供应商账单未取得；通过后已停止额外调用。源码/测试指纹`644f765ee6aa5687a13c118dddee12345ffba75d5a2609bfd4c0ba8795dc6da7`，运行文件指纹`5e64f13102b389173e1222d58bc3ec739e7a249dcd074240326f0280b9e22a3b`；18项源码变化、tracked/untracked、配置及dist另有逐文件指纹。报告`docs/d8-verification-2026-11-09.md`，清单`docs/d8-verification-selections-2026-11-09.json`，矩阵`docs/d8-acceptance-matrix-2026-11-09.md`，证据索引`tmp/d8-20261109/evidence-index.json`。27个本次自有验证库残留为空，16张最终桌面/移动截图已实际查看；历史记录保留。

- **当前结论（2026-11-09 D7）**：D7 **通过**，具备进入 D8“办理跟进、异常反馈与会话恢复”的条件，本次未启动 D8。UX01—UX18 全部适用并通过，五角色及纯/复合身份真实页面、组织/对象范围、独立签字、自审批拒绝、隐私白名单、切身份/撤权/迟到响应、跨入口事实、已付失败与零元补正均有证据。最终同一运行源码的 D1—D7/P7/P8 API 整组 233/233；D7 页面 9、采购 5、入职 5、生命周期 4、补正 16、已付补正 5 分组通过，覆盖重叠不累计为唯一用例数。Python 单元 728、前端 172、OPA 73/73、类型/构建及相关静态检查通过；旧全仓 lint 12 项、历史目录/页面时序间歇风险和原失败保留。独立 D7 台账累计 12 次真实模型调用，预留 USD0.06757980/0.30，usage 估算 USD0.0143280，供应商账单未取得；单轮0.06和内部限制保留，已停止额外收费。模型处理/会话路径与D6最新收尾及配置哈希相同，D7最终两分支真实模型页通过，后续展示/只读GET变化按逐文件适用性和真实复测闭合。源码指纹 `16a4fbab0bdf7cf9ad3d77c08c18a9b4364b8396783586b6d3f217398f2703e9`，运行文件指纹 `552fa2418d26ccb9c6b04d82de0bd7109ddbb025d48f5ba9f6d16e705c5a9ca4`，HEAD及tracked/untracked、配置、构建产物另有逐文件指纹。报告 `docs/d7-verification-2026-11-09.md`，清单 `docs/d7-verification-selections-2026-11-09.json`，UX矩阵 `docs/d7-acceptance-matrix-2026-11-09.md`，权限矩阵 `docs/d7-role-business-permissions-2026-11-09.md`，证据索引 `tmp/d7-20261109/evidence-index.json`。本次自有验证库残留为空，不操作真实企业审批、支付或通知；原执行器未重写。以下旧阶段结论及“D7未开始”语句均为当时历史，原文保留。

- **当前结论（2026-11-08 D6 closeout）**：D6 **通过**。两个缺口已关闭：临时授权修复后真实模型页完成原到期申请completed/对应grant expired/精确回收/唯一收据；转岗真实模型页完成本人接收、双侧及独立new_access审批、保留撤销新增核验。D6查询schema修复后四个API4/4、三条模型页面3/3同最终源码重新实测通过。最终D6完整14/14、兼容79/79、Python单元703及相关静态/前端类型构建通过；原运行代码未变的生命周期109、转岗20、expiry9与P8证据沿用。原分页风险及本次孤立夹具policy拒绝均保留，未宣称永久修复。原台账追加审计0.30→0.45，最终87 calls，预留USD0.37588650，余USD0.07411350，usage估算USD0.0733377，供应商最终账单未取得；已停止收费。内容指纹`69ddb9586742c4f477035eb5cf7f498c12199dae80c559b12d30ebb73129e5b7`。报告`docs/d6-closeout-verification-2026-11-08.md`，清单`docs/d6-closeout-selections-2026-11-08.json`，索引`tmp/d6-closeout-20261108/evidence-index.json`。具备进入D7条件，本次未启动D7。以下旧D6未通过及预算不足条目均为当时历史，原文保留。

- **当前结论（2026-11-08 D6）**：D6 **未通过**，不进入 D7。四个真实模型 API 4/4、离职真实模型完整页面通过；临时页面实际到期回收后终态读取时序失败，等待修复后的零收费三页面整组已复验，尚无修复后付费通过；转岗真实模型页面未完成。D6 确定性 14/14、D2/D3/D4/D5 79/79、原核心整文件 14/14、expiry/races 9/9，转岗完整组与最终页面结果见 selections；原109项历史批次108/1；收尾完整同组109 passed / 0 failed / 0 errors / 0 skipped、exit 0，历史传输异常根因未证实修复。Python 单元696、前端158及vue-tsc/build、OPA73/73、相关静态检查通过；历史全仓静态问题保留。原D6台账59 calls，保守预留USD0.29489850/0.30，余额USD0.00510150，原守卫拒绝新完整模型轮，已停止收费。运行源码SHA256 `4ea8336ec3ac8b5cd660f01a0128973eb80c727aa93b048e4b4b37cc2b54592e`，内容指纹 `0e027bdb9ccb3c2af7e5f4c292346b2606c2311a0085132ef119a7a7e82693a5`。报告 `docs/d6-verification-2026-11-08.md`，selections `docs/d6-verification-selections-2026-11-08.json`，索引 `tmp/d6-20261108/evidence-index.json`。以下保留历史记录。

- **当前结论（2026-11-08 D5 final）**：D5 **通过**。最后查询顺序修复后的同一最终源码/配置上，真实模型 API 有 HR/无 HR 2/2、普通入职/高额采购模型页面 2/2 全部重新实测通过；高额保持三次模型调用，模型证据实际进入 proposal/preview，明确确认、原整单审批、财务前 worker 零付款/订单/席位、最终订单/逐人席位/8 条收据/ledger/余额均核对。最终 D5 完整确定性组 15/15、原 P8 探针 2/2、Python 单元 685 项、前端 156 项及 vue-tsc/build 通过；相关代码未变的结构化页面 5/5、D2/D3/D4/P7/P8 106 项、P5/P6/D3 95 项、OPA 73/73 证据保持适用。最终源码 SHA256 `7dbb5f8f14d9680a008663aaf9a0d4e2f22eb753fde41ddc9af30839f76d449c`。同一原台账最终 34 calls，预留 USD 0.16437570/0.30，已停止收费调用。报告 `docs/d5-final-verification-2026-11-08.md`、selections `docs/d5-final-verification-selections-2026-11-08.json`、索引 `tmp/d5-final-20261108/evidence-index.json`。下一项可进入 D6“离职、转岗与临时授权助手”，本次未启动。

- **历史结论（2026-11-08 D5，追加预算前）**：D5 确定性后端 15/15、最终真实页面 5/5、P8 失败探针 2/2、Python 非 integration 683 项、前端 156 项、D2/D3/D4/P7/P8 回归 106 项、P5/P6/D3 完整组 95 项、真实 OPA 策略 73/73 通过。真实模型 API r2 有 HR/无 HR 2/2 通过，普通入职模型页面在旧模型代码状态通过。高额采购真实模型两次均未到 proposal：一次 `assistant_fact_source_missing`，一次 `assistant_model_call_limit`；最后查询顺序修复因累计预留不足未复测。当时 D5 **未通过**，不进入 D6。台账 23 calls、reserved USD 0.10801980、remaining USD 0.01198020。报告见 `docs/d5-verification-2026-11-08.md`，选择清单见 `docs/d5-verification-selections-2026-11-08.json`，证据索引见 `tmp/d5-20261108/evidence-index.json`。

- **当前结论（2026-11-08 D4）**：D4采购 Agent 验收通过。确定性真实浏览器七场景 7/7 通过；统一 D4 费用台账累计 48 次、预留 USD 0.23747670/0.24；真实模型 API smoke 最终 4/4 通过；真实模型参与的采购/复用浏览器闭环 4/4 通过。最终模型为 deepseek/deepseek-flash，空库存两例为 request_quote，复用许可两例为 reuse_license；模型结果实际进入 proposal/preview，确认前零业务写入，后续审批、worker、订单/seat/ledger/receipt 核对通过。D2/D3/D4/P7/P8及必要D5集成回归 220 passed，前端 149 tests/build 通过。全仓库 ruff 仍有历史 docs/review_probes/test_d3_evidence_review_20261106.py 的 12 个既有问题，D4 相关文件静态检查通过。报告见 docs/d4-verification-2026-11-08.md，机器清单见 docs/d4-verification-selections-2026-11-08.json；下一项为 D5 入职助手验收。
- **当前结论（2026-11-07 r5）**：D3修复后真实DeepSeek两分支在同批、同代码上2/2通过。
  empty→request_quote、reuse→reuse_license，6次调用、4次工具、零申请/零业务写入。
  用量估算USD0.00561180、预留USD0.02784810；r4与续办累计预留USD0.05373960。
  D3真实模型准入缺口已关闭，可进入D4采购验收收尾；D4/D5自身剩余验收仍需完成。
  见docs/d3-real-model-r5-verification-2026-11-07.md及对应selections。下面各条为历史状态。

- 2026-11-07：D0–D5 均有验收报告；D3 工程缺陷已关闭但**真实模型验收未通过**；D5 真实模型仍未完全通过
  （HR 引用字段根因未知、额度仅剩 1 次）；D6–D10 未开始。
- 2026-11-07 D3 真实模型 r2：已获明确批准并执行唯一批次（ID `d3-approved-20261107-6calls`，
  6 次 / 总额 ≤ $0.12 / 单轮 ≤ $0.06）；结果为 `1 failed, 1 passed`——`reuse` 分支真实模型通过，
  `empty` 分支第三次响应非法 JSON（`model_protocol_invalid` / `json_invalid`），6 次额度用尽、
  `reserved_usd=0.02583030`。**D3 真实模型验收仍未通过**；复验需新一轮明确批准。
  见 `docs/d3-real-model-closeout-r2-2026-11-07.md`。
- 迁移 head：`0035_followup_explanations`（D8 前为 `0034_onboarding_batches`）。
- 2026-11-07 D3响应诊断准备：增加受控结束原因、长度、解析位置与逐例smoke证据；本轮零收费调用。
  定向复核6例、最终诊断/预算24例、兼容17例、前端149例通过；大组81通过/3失败及其复验日志保留。
  r2历史empty具体响应仍未知，旧D3账本6/6保持；共享适配器已修改，须新授权后同时复验reuse与empty。
  见docs/d3-model-response-diagnostics-verification-2026-11-07.md，不启动D4至D6新开发。
- 待用户指定下一阶段后才开工（D6 本轮明确不启动）。
- 2026-11-07 D3恢复重验定位：补充恢复拒绝分类、阶段/耗时及脱敏执行证据保留；原完整选择85项、扩展104项、
  D2/D4/D5兼容大组131项通过，最终诊断/JSON/预算单元43项通过，定向复验见本轮报告。
  历史3个恢复失败本轮未复现，具体根因仍未确定，不因整组通过宣称间歇问题已修复。
  本轮零收费调用，旧D3批次6/6及其他账本保持；真实reuse/empty复验仍需新明确授权。
  见docs/d3-recovery-investigation-verification-2026-11-07.md；不启动D4至D6新开发。

- 2026-11-07 D3 r3：用户明确批准并执行一批，ID `d3-approved-r3-20261107-174129-6calls`；
  6/6用尽，预留USD0.02583030、usage估算USD0.00788460。empty通过，reuse第三次响应
  `finish_reason=length`且正文长度0，真实模型总验收未通过。旧账本保留，没有自动收费重试。
  已核对提供方默认思考模式，针对deepseek/deepseek-flash显式设置thinking.type=disabled，
  保持900输出token和严格JSON/来源/预算限制。模拟契约先1失败/2通过，修复后单元27项及
  D3/D4/D5相关集成44项通过，语法/Ruff/格式通过。修复后真实模型尚未调用，须新批准批次。
  见docs/d3-real-model-r3-and-flash-fix-2026-11-07.md；不将r2和r3各成功一例拼成当前版本通过。

- 2026-11-07 D3 r4：用户明确批准并执行ID `d3-approved-r4-20261107-175952-6calls`，
  6/6用尽，预留USD0.02589150、usage估算USD0.00507360。reuse通过，empty第三次完整JSON
  被Decision根级value_error拒绝；本批未出现length或空正文。真实模型验收未通过，未追加调用。
  已确定性复现并修复模型可见schema缺少one_step约束的问题，澄清建议询价与实际quote的区别，
  增加允许列表规则诊断，原服务端拒绝条件保持。修复前10失败/7通过；修复后单元44项、
  D3/D4/D5相关集成61项及语法/Ruff/格式通过。修复后真实模型效果未验证，不能报完整通过。
  见docs/d3-real-model-r4-and-schema-fix-2026-11-07.md。旧预算保持，不自动重试，不合并历史成功样本。

- **当前结论（2026-11-10 D9 最终收尾）**：D9 **通过**，具备进入 D10“演示交付、文档与最终独立复核”的条件，本次未启动 D10。修复 `core/assistant/model.py` 的模型可见来源关系：Fact 只枚举当前真实观察或已保存 user fact 的合法映射，候选 evidence 只枚举实际组/条目 ref；入职候选必须包含具体 person 与 template 条目。服务端严格来源校验、权限、编译、原幂等和执行器未改。P01—P04/O01—O04 最终固定任务 8/8 通过，F/R 八例以 22 次实际观察 envelope 等价比较适用，冻结 16/16 最终适用；F02=protected、F03=ambiguous。P03 完整完成一席改两席、旧报价过期、新报价、旧确认拒绝、合法候选和 preview，确认前无业务效果。采购 P01、普通入职 O01、高额附带采购 O02 三条真实模型页面均通过，模型候选进入草稿/proposal/preview，原审批、worker、MCP initialize/list_tools/call_tool、订单/席位/ledger/余额/receipt 均有证据；O02 主管后 worker 保持零写入，财务后 505400 cents、2订单、2席位、8收据。最终来源/查询指导 66 passed，非集成单元 790 passed（744 deselected），D9/D3/D4/D5/预算安全完整组 74 passed，结构化入职 5/5，模型页面3/3；历史失败和目录503/审批锁/全仓静态风险保留。D9 台账 `tmp/d9-20261109/model-call-budget.json` 267 calls，累计预留 USD0.96776220/1.00，usage估算USD0.1730565，供应商账单未取得，收费调用已停止。最终源码指纹 `855e73377cacc398749f86291c7cec3a19ee9b829f64b4a1eab5d42cfd5b48b3`；报告 `docs/d9-final-verification-2026-11-10.md`，结果 `docs/d9-final-model-results-2026-11-10.json`，selections `docs/d9-final-selections-2026-11-10.json`，矩阵 `docs/d9-final-acceptance-matrix-2026-11-10.md`，预算 `docs/d9-final-budget-2026-11-10.json`，证据索引 `docs/d9-final-evidence-index-2026-11-10.json`。`

- **当前结论（2026-11-10 D10 最终收尾）**：D10 **通过**。本轮只新增演示文档、索引和隔离证据，没有修改运行代码、模型输入、协议、候选编译、业务投影、权限或执行路径，因此 D9 的 16/16 最终模型证据适用于当前代码；D10 新增真实模型调用为 0，D9 费用台账保持 267 次 / 累计预留 USD 0.96776220。三条真实页面节点均退出 0：采购修订（父申请 cancelled、后继 succeeded、1 笔订单）、高额采购跨界面（3 笔订单、3 个席位、1 笔退款、MCP receipts）、人员离职交接后接收人失效（保留 2 笔交接收据、forbidden effects=0、阻塞/部分完成）。D10 隔离会话 `tmp/p9-live-demo-20261110-115752` 已启动、健康检查、停止并清理自有数据库；最终 status 为 stopped。报告 `docs/d10-acceptance-report-2026-11-10.md`，演示与操作单 `docs/d10-demo-runbook-2026-11-10.md`，双界面说明 `docs/d10-dual-interface-usage-2026-11-10.md`，契约复核 `docs/d10-contract-audit-2026-11-10.md`，AG01—AG18 矩阵 `docs/d10-ag-matrix-2026-11-10.md`，证据索引 `docs/d10-evidence-index-2026-11-10.json`，命令索引 `docs/d10-command-index-2026-11-10.json`。历史 503、审批锁竞争、全仓静态问题、未知供应方结果和真实 SaaS/SSO/HRIS 未接入仍保留为风险；不创建 D11。
