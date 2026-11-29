# D7 审批运营工作台与统一业务投影验收（2026-11-09）

D7通过，具备进入D8的条件；本次未启动D8。UX01—UX18全部适用，五角色真实页面、权限、跨入口业务事实、异常状态及必要回归有通过证据。原执行器、付款与独立审批规则保持。当前源码包含未提交和未跟踪文件，不能仅凭HEAD复现。

## 用户问题与可用流程

员工、主管、HR、财务、安全按真实组织职责和能力进入首页，优先显示可处理事项、进度和关注项。复合身份的工作视图仅筛选列表；读写操作继续由原API及OPA鉴权。采购目录/申请、财务账务和规则配置分为独立入口。批准前必须看到当前批准范围、金额、版本、依据及核对清单，未来关口没有批准按钮。

最初读取了AGENTS、双界面阶段方案、v2工作台规格、D6最新通过收尾、D1/D2/P7/P8契约及现有实现。执行顺序为现状和权限分析→最小投影/界面修改→单元/类型/静态验证→真实API/浏览器与异常业务→失败修复和复验→证据归档。原始状态见[baseline](../tmp/d7-20261109/baseline.json)与[源码基线](../tmp/d7-20261109/baseline-source.json)。

## 修改与契约

`core/graph/business_projection.py`明确识别采购、入职、组合采购、离职、转岗、临时授权、退款及未知旧类型；补正保留原申请关联和金额口径。旧类型缺失时显示历史缺失，不套用入职。助手、原申请入口、工作台列表和详情共用授权业务事实；浏览器不维护第二份业务状态。候选人标注尚未指派，申请使用人不作为交付凭证。付款从真实ledger与非预演成功收据交叉核验，审批、执行、付款和交付分别显示。取消、过期及结案保留已发生效果。

`apps/api/workspace.py`提供真实职责/组织版本与本人有效会话链接；审批摘要只公开授权白名单。API检查证实他人的私人聊天不随业务详情泄露，删除/过期/撤权后独立业务摘要与批准快照仍保留。`core/graph/stages.py`收紧采购主管的真实成员主管关系，返回原关口digest用于展示。没有扩大角色权限、修改原计划、批准快照或签字。

前端复用Card、Field、BusinessStatus、DataState、ActionPanel、BusinessSummary与精确金额转换。身份代次与权限版本变化清理敏感页面，真实延迟旧响应不能恢复财务内容。稳定分页沿用后端ID游标，同时间和翻页新增行无重复/遗漏；未知账户余额明确显示原因。规则使用精确元/分转换，4999.99、5000、5000.01及在途版本由后端原规则判定。不存在资金冻结或部门预算的合成展示。

桌面正文15px/1.6，卡片24px内边距、操作区320px；移动卡片16px，窄屏单列。DAG保留原依赖，小图紧凑，大图完整、手机等价列表；plan与gate逐值核验未被图形修改。金额、阶段和状态有文字，键盘可完成表单、选人和批准。

## 复现、失败与复验

全部旧失败保留于[命令索引](../tmp/d7-20261109/command-index.json)与[浏览器原始产物索引](../tmp/d7-20261109/browser-artifact-index.json)，不把失败组计入通过。主要修复链如下。

| 失败证据 | 根因与最小修改 | 修复后验证 |
|---|---|---|
| d7-api-r1 | 伪主管带标签但无真实主管关系仍可批准；收紧原关口资格检查 | 最终API整组及D7伪角色403专项 |
| d7-api-r3、ledger-r2 | 分页夹具重复使用同一报价，供应商按原规则返回quote_already_ordered；改每笔独立报价，不动幂等规则 | api-closeout-r3及最终完整API组 |
| pages-after、frontend-r1/r2 | 新组件状态、稳定身份刷新、错误focus及键盘字段选择的契约/测试适配；按原事实修复并保留错误证据 | 最终D7页面9项及前端172项 |
| refund-pages-final-r3、refund-diagnosis-r4 | 同内容identity轮询生成新数组，watch重置采购详情；改稳定多源watch | refund-pages-final-r5单例、procurement-pages-final-r3完整5项 |
| pages-final-r4 | 大图验收五商品夹具缺少原规则要求的主管例外解释，409正确；补实际exception_reason，不改业务规则 | D7页面r6含大小图，plan/gates不变、零订单 |
| onboarding-pages-final-r2 | 助手同时渲染统一摘要和旧采购交付摘要，真实页面出现重复区域；统一为同一业务摘要 | 入职r4完整5项 |
| business-pages-final-r1、lifecycle-pages-final-r3 | 原目录连接503/连接失败及页面路由读取时序；保留诊断，不能声称所有间歇根因均已消除 | 入职r4、生命周期r5及P8最终完整页；历史风险保留 |
| pages-final-r5、supplier-unavailable-repro-r1 | 停止本测试供应商后账户/流水GET未捕获ConnectError而500；仅只读边界映射TransportError→503 | supplier-unavailable-fixed-r1四例、pages-final-r6实际停止进程重测 |
| paid-correction-pages-final-r4 | 实际已完成，最后文本仍按旧“9998.00 元”匹配；改同值“¥9,998.00” | paid-correction-pages-final-r5完整5项，订单/席位/ledger/余额断言保持 |
| lifecycle-pages-final-r4 | personnel详情expect默认5秒与页面30秒预算不一致，真实API200后路由重验；增加URL/请求计时诊断并统一expect30秒 | temporary诊断单例通过、lifecycle-pages-final-r5完整4项；未声称间歇根因永久消除 |
| api-regression-final-r2：232通过/1失败 | P8 same_actor旧夹具finance有主管标签却无真实主管关系；在第一关即被D7正确拒绝。改为真实lead兼财务身份 | paid-controls-final-r3与api-regression-final-r3；第二独立签字403、零付款断言保留 |
| lint-final-r3/format-final-r3启动失败 | Windows PATH无ruff独立入口，未运行检查；保留无exit记录日志 | 改python -m ruff，lint-final-r4/format-final-r4退出0 |

个别旧批次因并行构建清dist而读取503，后续构建用`--emptyOutDir false`且页面已重测。宿主重载中断的三库按原日志精确确认ownership、0连接后逐库清理；不触碰业务/演示库。原始操作见[中断库清理](../tmp/d7-20261109/interrupted-database-cleanup.json)，最终自有验证库残留为空见[最终清理审计](../tmp/d7-20261109/database-cleanup-final.json)。

## 最终页面、API与命令证据

| 选择的批次 | 覆盖范围 | 实际结果 | 证据类别 |
|---|---|---|---|
| [api-regression-final-r3](../tmp/d7-20261109/api-regression-final-r3.json) | 真实 API/PG/OPA/MockCorp 与原 worker 回归；D1—D7/P7/P8 | 233 passed, 1 warning in 2215.24s (0:36:55) | real_api |
| [api-closeout-r3](../tmp/d7-20261109/api-closeout-r3.json) | 最终权限、账务分页、采购与阶段专项 | 61 passed in 240.58s (0:04:00) | real_api |
| [paid-controls-final-r3](../tmp/d7-20261109/paid-controls-final-r3.json) | 合法复合身份的独立签字及已付补正边界复验 | 15 passed in 252.23s (0:04:12) | real_api |
| [pages-final-r6](../tmp/d7-20261109/pages-final-r6.json) | 五角色、键盘、依赖图、200%、未知余额、跨入口与迟到响应 | 9 passed, 1 deselected in 336.59s (0:05:36) | real_browser |
| [procurement-pages-final-r3](../tmp/d7-20261109/procurement-pages-final-r3.json) | 采购、退款、分配与付款失败页面 | 5 passed in 289.99s (0:04:49) | real_browser |
| [onboarding-pages-final-r4](../tmp/d7-20261109/onboarding-pages-final-r4.json) | 入职与组合采购页面 | 5 passed in 373.47s (0:06:13) | real_browser_scripted_model |
| [lifecycle-pages-final-r5](../tmp/d7-20261109/lifecycle-pages-final-r5.json) | 离职、阻断、转岗、临时授权页面 | 4 passed in 704.86s (0:11:44) | real_browser_scripted_model |
| [correction-pages-final-r3](../tmp/d7-20261109/correction-pages-final-r3.json) | P8 补正、交接与延迟响应页面 | 16 passed in 1328.15s (0:22:08) | real_browser |
| [paid-correction-pages-final-r5](../tmp/d7-20261109/paid-correction-pages-final-r5.json) | 已付补正、零元剩余、API/worker重启页面 | 5 passed in 793.06s (0:13:13) | real_browser |
| [real-model-final-r2](../tmp/d7-20261109/real-model-final-r2.json) | 真实模型两分支到方案、确认、原审批与实际收据 | 2 passed in 231.14s (0:03:51) | real_model_and_browser |
| [units-closeout-r1](../tmp/d7-20261109/units-closeout-r1.json) | Python 非 integration 单元组 | 728 passed, 713 deselected in 195.36s (0:03:15) | unit |
| [frontend-closeout-r1](../tmp/d7-20261109/frontend-closeout-r1.json) | 前端组件替身组，独立于真实权限验收 |       Tests  172 passed (172) | component_mock |
| [types-closeout-r1](../tmp/d7-20261109/types-closeout-r1.json) | vue-tsc 类型检查 | exit 0 | typecheck |
| [build-closeout-r1](../tmp/d7-20261109/build-closeout-r1.json) | 最终 vue-tsc 与 Vite 构建 | exit 0 | build |
| [lint-closeout-r2](../tmp/d7-20261109/lint-closeout-r2.json) | D7 相关 Python 静态检查 | exit 0 | lint |
| [lint-final-r4](../tmp/d7-20261109/lint-final-r4.json) | 最后测试身份修改的静态检查 | exit 0 | lint |
| [format-closeout-r2](../tmp/d7-20261109/format-closeout-r2.json) | D7 相关 Python 格式检查 | exit 0 | format |
| [format-final-r4](../tmp/d7-20261109/format-final-r4.json) | 最后测试文件格式检查 | exit 0 | format |
| [opa-closeout-r1](../tmp/d7-20261109/opa-closeout-r1.json) | 真实 OPA 策略 73/73 | 73/73 | real_opa |
| [supplier-unavailable-fixed-r1](../tmp/d7-20261109/supplier-unavailable-fixed-r1.json) | 账户/流水 GET 的连接与超时异常复验 | 4 passed in 0.16s | unit_transport_injection |

不将重叠批次数字相加为唯一总数。D7页面`1 deselected`是已有改造前基线采集用例，独立执行并保留before截图，不属于跳过验收；`units`的713 deselected是显式分离integration组，integration另经verify_integration运行。没有skip/xfail、删断言或改变业务成功语义。实际完整命令、起止、退出码与前后源码哈希在各JSON及[command-index](../tmp/d7-20261109/command-index.json)。

[UX六列矩阵](d7-acceptance-matrix-2026-11-09.md)逐项映射要求、实现、测试、证据及结果；[角色×业务×操作矩阵](d7-role-business-permissions-2026-11-09.md)包含对象范围及实际证据。真实Edge网络记录验证财务不请求无权入职目录、员工不请求账户/流水；直调伪主管/跨范围/自批/未来关与重复签字继续拒绝。主管确认高额采购后订单、付款为零。已付款交付失败、3席1人、不分配、复用、部分绑定失败、零元补正和不重复付款均核对实际状态及收据。

原始截图、网络请求、业务快照/收据、API/worker/supplier日志与命令输出由[evidence-index](../tmp/d7-20261109/evidence-index.json)定位。[视觉复核记录](../tmp/d7-20261109/visual-review.json)注明实际已查看图、原图SHA及观察；1920×1080、1440×900、1280×800、768×1024、390×844与原生200%均已实测。before原图保留独立采购的假0人及错误入职字段，after原图已修。

## 真实模型与替身边界、费用

本次新增真实模型12次，包括两批各2个真实模型浏览器场景；选择最终`real-model-final-r2`两分支作为模型验收。真实DeepSeek empty/reuse观测进入方案，经明确确认、原审批和worker，实际订单/席位/收据/ledger均核对。未用替身代替必要模型复测。D5/D6确定性页面使用明确标识的ScriptedModel，仅证明真实界面和业务链，不计模型成功。

最终模型批次后有8个运行文件变化，逐文件理由在selections的`model.presentation_changes_after_real_model`。变化限于只读投影/关口digest、财务GET错误边界和页面缓存/布局；没有修改模型结果到proposal编译、确认摘要、会话关联或共享协议。`core/assistant/`、`core/memory/`与`apps/api/assistant.py`同D6最新收尾逐文件哈希及.env相等，详见[模型路径适用性](../tmp/d7-20261109/model-path-applicability.json)。模型批次后的受影响API及页面已真实重测，未把旧模型页面冒充最终UI截图。D6以2026-11-08 closeout passed为准，旧未通过/预算不足条目仅为历史。

D7独立持久账本累计12次，保守预留USD 0.06757980 / 0.30，usage估算USD 0.0143280；供应商账单未取得，invoice为null。预留余额USD0.23242020。每轮最大预留USD0.01693020，低于0.06，应用每轮3次模型/6次工具/900输出token限制保留。并发保护、调用前预留、原子写入、失败费用留存和重启续算通过测试，不重置账本，不挪用D3—D6。通过后已停止额外收费。原账本及逐调用usage在[费用索引](../tmp/d7-20261109/fee-summary.json)。列表/账务/审批刷新不调用收费模型。

## 源码兼容与可重复场景

Git HEAD `8c1339d1a0f7e08d51340d28680e9dde09d3411a`，完整tracked/untracked源码指纹`16a4fbab0bdf7cf9ad3d77c08c18a9b4364b8396783586b6d3f217398f2703e9`，运行文件指纹`552fa2418d26ccb9c6b04d82de0bd7109ddbb025d48f5ba9f6d16e705c5a9ca4`，.env SHA256 `0c0c05875760f251c567654b854b4507f8e929f37880d680da0c36d39884717e`。分别记录文件SHA、tracked/untracked归属及构建产物，见[final-source](../tmp/d7-20261109/final-source.json)、[source-ownership](../tmp/d7-20261109/source-ownership.json)与[source-applicability](../tmp/d7-20261109/source-applicability.json)。共47个源码/测试文件相对D7基线新增或改变；AGENTS和docs另记录配置/文档指纹。没有新迁移，head仍0034；原core/tools、jobs、procurement、access_lifecycle执行路径相对D7基线哈希未变。

最终`api-regression-final-r3`整组在同一运行源码上重测，排除了r2运行期间修改展示/只读GET造成的版本歧义。P8两组页面运行期间仅财务GET错误映射发生变化，未影响其审批/付款/交付/重启路径；最终D7页对该GET故障行为再次实测，完整API组同最终实现通过。其他最终采购、入职、生命周期、D7页面与前端/单元批次的运行文件同最终实现；测试夹具/格式变化独立记录，不伪称整份源码指纹始终相同。

所有数据库批次使用`python -m scripts.verify_integration`随机自有库并执行head→base→head；真实OPA、worker和MockCorp，审批使用合法测试身份。故障注入包括停止自有supplier、授权撤销、实际响应延迟、供应商绑定失败、过期/哈希破坏，仅用于制造拒绝或失败，不写数据库成功状态。恢复通过原申请/原关口/收据完成。

## 限制与下一阶段依赖

D7范围内没有未验收UX项。验收仅针对隔离MockCorp及本机栈，不覆盖真实企业审批、银行支付、邮件通知或多租户生产运维。供应商最终账单尚待外部提供。未知旧业务类型保持只读历史缺失，不推断原数据。

旧全仓ruff检查`lint-repository-r1`仍有`docs/review_probes/test_d3_evidence_review_20261106.py`的12项既有问题，未顺手修改；D7相关静态检查通过。旧目录503、键盘一次409及人员详情时序现象的永久根因未全部证实，原失败记录与最终完整通过复验同时保留；本报告不承诺这些历史间歇现象永不再发生。D8可基于已通过的事实投影、权限和证据继续办理跟进、异常反馈与会话恢复，本次未开始D8。
