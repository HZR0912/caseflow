# D3 模型响应诊断与收费复验准备

日期：2026-11-07，Asia/Shanghai。证据目录：tmp/d3-response-diagnostics-20261107。

## 用户问题与实际可用流程

r2 的 reuse 分支已通过真实模型验收；empty 在第三次模型响应被严格 JSON 校验拒绝，返回 structured/waiting。历史响应未保存，现存日志无法定位具体响应内容或错误位置。本轮增加下一次失败可用的脱敏诊断，不推定历史失败来自代码围栏、截断或其他具体格式。

当前无新收费授权。原 D3 批准 ID d3-approved-20261107-6calls 已耗尽6次，预留USD0.02583030、launch_claimed=true；旧账本保持。现有deepseek-flash与费率配置齐全，默认预检0网络调用；进程预算关闭与旧批次已耗尽分别记录。

## 修改与契约

- core/assistant/model_diagnostics.py：只记录受控finish_reason、内容类型、字符数、UTF-8字节数、外层响应字节数、解析错误offset/line/column。未知结束原因映射unknown，缺失为missing；不保存自由文本错误消息或内容片段。
- core/assistant/model.py：Reply新增可选结束原因/响应长度，兼容原三参数构造。区分外层提供方JSON错误、响应包结构错误、内容类型/长度错误与usage包错误。仍请求JSON object模式，不改请求提示词、输出token上限、重试或业务协议。
- core/assistant/runs.py：在原身份绑定加密payload内追加model_responses轨迹，保存已通过schema的工具枚举/来源句柄/候选动作及服务端裁决；失败增加安全diagnostic。JSON诊断分析只在原严格解析失败后运行，不抽取、不修补、不接受部分JSON。
- scripts/d3_smoke_evidence.py、scripts/d3_model_smoke.py、tests/d3_model_smoke.py：每个成功/失败样本在验收断言前保存独立JSON，并使用排他创建避免覆盖；目录按批准账本绑定。pytest启用-s，同时保留通过样本stdout。记录观察摘要、模型动作、服务端裁决、用量、逐业务字段快照比较与申请数量；快照不落原值。
- 新增两组诊断测试，显式标注合成HTTP模型响应与合成协议样本，不能作为历史真实响应回放。

无新迁移，head仍为0034_onboarding_batches。原API路径、请求、确认、批准、业务执行与账务语义保持；返回payload仅增加可选字段。旧运行没有新增诊断字段时不补造。原权限、预算锁、调用计数、费用预留和失效规则保持。

## 复现、失败与复验

本轮精确命令、退出码、日志SHA256和源码指纹见同名selections JSON。数据库全部经scripts.verify_integration随机自有库执行head→base→head，确定性组PLANNING_PROVIDERS=[]；模型网络为显式MockTransport，paid=True只验证适配器及预留机制，不发生收费HTTP请求。

首轮integration-06新增4例均在第二次请求前被测试替身的单轮USD0.02预留上限拒绝，原D3/目录36例通过。该替身按1USD/百万tokens费率保守计费，单次预留约USD0.010831；三次需更大测试空间。仅将新测试替身单轮上限设为USD0.06，未改真实配置/任何批准额度。原失败日志与四份样本保留。

初始ruff检查的格式/导入失败保留在lint-initial-04.log，修复仅限本轮文件；不把格式化命令算测试通过。

| 批次 | 退出与实际结果 | 含义 |
|---|---|---|
| units-03 | exit0，23 passed | 初版诊断/预算单元组 |
| integration-06 | exit1，4 failed /36 passed，351.57s | 新替身预算不足；原D3 32例及目录4例通过 |
| integration-final-09 | exit1，3 failed /81 passed，475.54s | 两个合法样本首次完成，但同键恢复依据重验返回waiting；原工具预算用例也在恢复重验时返回同类原因 |
| compatibility-14 | exit0，17 passed /1 warning，185.65s | D2完整13例及既有D4/D5观察依赖模型路径4例 |
| failure-recheck-17 | exit0，6 passed，85.06s | 新诊断5例及原工具预算用例逐项串行复验，未放宽断言或超时 |
| units-final-16 | exit0，24 passed，9.48s | 增加runner输出持久化配置测试后的最终单元/预算组 |
| build-12 | exit0 | vue-tsc及Vite构建 |
| components-13 | exit0，149 passed /24文件 | 完整前端组件组 |
| lint-final-19 | exit0 | 本轮8个Python文件ruff check及format --check |
| compile-final-20 / head-final-21 | 各exit0 | Python语法编译；唯一head=0034_onboarding_batches |
| units-evidence-23 | exit0，24 passed，7.12s | 最终证据输出区分模型提议与服务器接受，包含拒绝候选提议保留测试 |
| lint-closeout-24 / compile-closeout-25 | 各exit0 | 最终8文件静态/格式/语法检查 |

integration-final-09的三个失败保留为失败，不能把6项复核记为该84项批次全绿。恢复原因为assistant_evidence_changed_or_unavailable；当时日志未记录具体子原因，不能断定是超时还是来源变化。串行复核合法empty/reuse同键读取分别耗时3.602/2.820秒，返回原completed结果且总调用仍3次；非法样本恢复也保持原诊断。没有增加原8秒重验边界。兼容组1条警告来自既有角色裁剪测试的Pydantic roles序列化类型，未改原断言。

## 页面或MCP证据

本轮修改后端诊断与验收工具，未改前端源文件。类型/构建与前端组件按当前工程执行，实际结果见清单；未新增浏览器或MCP验收，不将ASGI测试称为浏览器/生产供应方证据。

## 真实与替身边界

收费模型调用为0。合成合法样本要求mode=model、status=completed、对应候选request_quote/reuse_license、来源合法、executable=false及业务快照不变；mode=model在这些测试中来自显式HTTP适配器替身，报告不计真实模型通过。非法第三次响应必须structured/waiting，诊断位置来自该合成字符串；提供方外层JSON错误也必须严格拒绝。同键恢复不得新增调用。

不记录密钥、endpoint、原始敏感响应、完整业务上下文、reasoning_content或隐藏推理。finish_reason只作元数据，不能单独证明历史响应为什么失效；解析器无法提供位置时记录null。错误定位单位为字符offset，line/column从1开始；响应字节数与内容UTF-8字节数分别记录。

四份最终合成样本在tmp/d3-response-diagnostics-20261107/synthetic-cases-17的valid/invalid子目录，分别包含empty.json与reuse.json。非法字符串长度10、位置offset10/line1/column11及length结束原因全部由测试显式构造，仅验证分类与投影。不是r2历史响应重建。外层JSON错误测试额外验证同键不重复调用、usage未知且预留仍消耗。

随后只补充smoke证据投影：即使服务端因证据拒绝候选，model_next_step仍从最后一个schema合法的模型提议读取动作/句柄；server_verdict独立记录接受与否、模式、状态及原因。最终单元组复验通过。上述17号样本保留原投影文件，未覆盖重写；新增可选裁决字段的断言见23号单元日志。

## 未完成项与下一阶段依赖

D3真实模型验收仍未通过，历史empty根因未知。共享模型适配器发生增量修改，收费复验必须重新验证reuse与empty两个分支，不能只重试empty或沿用旧reuse替代当前代码证据。

待批准的最小完整批次：2个样本，每例最多3次模型、6次工具，合计最多6次模型/12次工具/5400输出tokens；总额USD0.12、单轮USD0.06。新批准ID须在用户明确授权后创建；保留原已耗尽账本，不重置、不退款。只执行一批，不自动追加失败重试。若再次失败，先根据新增安全诊断定位，再决定是否需要下一次授权。

本轮不启动D4至D6新开发；D4/D5已有成果保留，依赖D3真实模型的准入仍阻塞。用户无需重新提供模型名、费率或在聊天发送密钥。

结论：不收费诊断与证据准备已通过针对性复验；D3真实模型验收仍未通过。没有新调用授权，未执行收费复验。原r2报告、selections、失败日志、旧账本和34个迁移的指纹核对见本轮清单；本报告保留较大回归批次的实际失败与单独复核结果。
