# D3 恢复重验定位与诊断修复

日期：2026-11-07，Asia/Shanghai。工作区：D:\AI item\caseflow。
原始证据目录：tmp/d3-recovery-investigation-20261107。
完整命令、退出码、日志及源码SHA256见同名selections JSON。

## 用户问题与结论

本轮完成了不收费的恢复诊断与证据保留修复，重跑原完整选择和D2/D4/D5兼容路径。历史3个恢复失败本轮没有复现，不能把它们归因为超时、证据变化或夹具污染，也不能宣称其业务根因已修复。已确认的缺陷是：恢复投影合并多个异常并丢弃具体原因，还会丢失用于smoke审查的模型动作和观察摘要。本轮修复这两处信息丢失。

真实模型调用为0。deepseek-flash及输入/输出费率均已安全核对存在；旧D3批准批次6/6耗尽、账本保持。当前具备继续受控定位及申请有限收费复验的技术准备，真实模型验收仍未通过；本报告不批准收费，也不启动D4至D6新开发。

## 调用链、生命周期与根因证据

同键POST进入Runs.start后恢复Runs.get，不重新reserve或调用模型。get首先经Conversations.get复核会话租户、所有权、组织范围摘要和当前业务准入，然后读取原assistant_runs。当前版本的加密结果才会解密。存在观察时，在原TOOL_SECONDS=8边界中顺序reauthorize：检查有效期和查询schema，重新读取原服务并比较version_digest；quote分支只重读目录，不另建报价。随后validate_current再次检查轮次版本。

原catch把ApprovalError、GrantError、HTTPException、HTTP错误、TimeoutError及数据格式异常合并为assistant_evidence_changed_or_unavailable，隐藏decision和observations。原日志没有记录被捕获异常，无法从该通用原因恢复具体根因。该失败仅是返回投影，不覆盖持久结果，这也是短暂故障解除后可按同键恢复、无需再调用模型的基础。以上行为及8秒限制保持。

历史integration-final-09为81 passed /3 failed；failure-recheck-17为6 passed，两份文件及指纹保留。失败点为两个合法采购观察分支的同键重读，以及第七次工具预算拒绝后的恢复。它们与r2真实empty第三次响应json_invalid是不同事件；历史模型原响应缺失，不能回推代码围栏、截断或其他具体响应内容。

大组与小组使用相同隔离夹具：每批随机自有caseflow_verify_*，每例closed-UUID租户，函数级连接池与客户端生命周期，原OPA和业务服务鉴权；均关闭真实模型或安装显式模型替身。本轮数据库工作负载串行执行，没有同时启动前端构建。原六文件选择按相同顺序重跑；当前85项较历史84项多出的runner证据单测来自上一轮后续补充，未删除原用例。

历史首例即失败，因此同批先前测试清理造成首例污染不能解释这一例。不能据此排除收集期全局状态、外部并发、瞬态依赖故障或来源变化。当前整组通过说明问题不是在本机此轮条件下每次必现的固定顺序错误，不能排除间歇问题。执行比较另存execution-comparison.json。没有用文件时间或某次构建重叠证明历史根因。

本轮原组首轮合法empty/reuse同键耗时3.019/2.820秒，第二组3.780/3.540秒，兼容大组1.628/1.294秒。均维持3次模型替身调用。延迟变化是真实测量，不能据此断定旧失败是8秒超时。

## 修改与兼容契约

| 文件 | 本轮变更 |
|---|---|
| core/assistant/queries.py | reauthorize增加可选进度容器，记录观察序号、合法工具枚举、读取/比较阶段和完成数量；继续执行原ACL、有效期和摘要比较 |
| core/assistant/runs.py | 捕获处增加受控拒绝分类与耗时；保留旧通用reason、waiting、空decision/observations；保留脱敏模型事件及观察摘要，不覆盖持久运行 |
| core/assistant/recovery_diagnostics.py | 新增诊断分类及受控观察摘要；不序列化异常正文、来源值或任意字段 |
| scripts/d3_smoke_evidence.py | 增加recovery_diagnostic；恢复拒绝时仍保留工具观察摘要、模型提议、服务端拒绝、用量与业务快照检查 |
| tests/test_d3_recovery_diagnostics.py | 合成异常分类、畸形摘要、真实8秒取消边界、元数据留存和零模型恢复测试 |
| tests/test_d3_recovery_integration.py | 真实恢复路由与存储，显式慢读/变化/拒绝供应方故障替身，故障解除后原键恢复与零业务写断言 |

API路径、请求体、轮次/确认/提交键及原P7批准链不变。result仅追加recovery_diagnostic、observation_summary等可选投影；旧客户端继续按旧reason处理，旧记录缺字段时不补造历史诊断。观察摘要和模型事件不是有效候选证据或授权。scope不允许读取会话时仍在解密/投影前拒绝。诊断不保存密钥、endpoint、个人原值、完整业务上下文、原始供应方敏感响应或隐藏推理。

诊断分类包含timeout、evidence_expired、evidence_changed、catalog_changed、source_unreadable、source_unavailable、version_conflict_reload_required、invalid_evidence。无法确认的拒绝标记unclassified_rejection，不猜测原因。进度只包含受控stage、工具、观察序号、完成数量和elapsed_ms。超时没有放宽；没有跳过重验、截取JSON、填补事实、修改waiting或放松任何原业务断言。

无新迁移，head重新确认为0034_onboarding_batches。34个历史迁移、策略、旧报告/日志、.env及预算账本指纹保持；AGENTS只追加本轮状态。未重写助手或执行器，未修夹具隔离或优化来源读取，因为本轮没有建立支持这类修改的根因证据。

## 实际验证与原始证据

| 批次 | 实际结果 | 范围 |
|---|---|---|
| group-diagnostic-01 | exit0，85 passed，430.52s | 原六文件完整选择，三个历史失败均包含 |
| group-final-06 | exit0，104 passed，318.96s | 原选择加新增恢复诊断与故障组 |
| final-original-and-compatibility-11 | exit0，131 passed /1 warning，640.85s | 原完整选择、新恢复组、D2全组、D4采购全组、D5 recovery全组 |
| diagnostics-final-15 | exit0，43 passed，16.96s | 最终诊断分类、严格JSON、smoke证据和并发/持久预算 |
| final-recovery-recheck-21 | exit0，28 passed in 85.92s (0:01:25) | 原6项、恢复分类及3类故障对最终源码定向复验 |
| configured-preflight-09 | exit0，network_calls=0 | 读取既有模型配置，configured/pricing_configured=true；未获新授权 |
| lint-recheck-20、format-closeout-18、compile-closeout-19、head-final-16 | 各exit0 | 相关Ruff、格式、语法编译及迁移head |

131项在收集后补充了503/未知拒绝的两项分类单测；没有将它们算入131项。43项单元及最终定向组对这些补充复验。各批次存在重叠，不能相加为唯一测试数。源码指纹以最终定向批次启动时记录及清单为准。

兼容组1条警告来自既有D2角色裁剪用例的roles列表/元组序列化，保留原角色和业务断言，未为消除警告修改权限。

所有数据库命令均为.venv/Scripts/python.exe -m scripts.verify_integration，保留随机自有库创建、head→base→head和只删本库的日志。完整参数及退出码逐条在selections内。PLANNING_PROVIDERS=[]，仅明确安装的ScriptedModel或HTTP MockTransport可产生模型模式结果，均不计真实模型通过。

本轮诊断单元16项初验通过；Ruff首次导入顺序失败、首次格式失败和后来RUF021括号检查失败均保留新命名原件，再按规则修正复验。没有覆盖失败证据。model-preflight-07在显式PLANNING_PROVIDERS=[]下显示未配置，是确定性禁用检查；configured-preflight-09才是既有安全配置检查，不混为配置缺失。

受控故障的证据示例：兼容大组slow在7999ms记录timeout/read_source/catalog；changed记录evidence_changed/compare_source；denied记录source_unreadable/read_source。慢读人为等待事件，变化和拒绝由明确供应方替身注入，不是历史故障回放。三类均保持waiting、原usage不变、隐藏候选/来源值；撤掉替身后原键返回原结果、模型调用仍2次、申请数0且供应方逐字段快照不变。

可重复成功场景为合法同商品观察后的empty/request_quote与reuse/reuse_license候选及原键恢复。关键失败场景包括超时、过期、变化、无权、畸形证据、非法JSON、预算耗尽；应拒绝的场景继续拒绝。D2覆盖身份隔离、确认过期/篡改、丢响应、并发与审计回滚；D4/D5兼容验证原审批、已付剩余范围和HR来源。

## 真实与替身边界、收费复验准备

本轮没有新增浏览器、MCP或独立进程重启验收。实际是PG/OPA及ASGI业务API/MockCorp测试，业务执行用原测试链；不将其冒充真实外部SaaS。前端未改，本轮没有重新执行前端构建/组件；上一轮149项及构建属于历史证据。Python工程未配置独立静态类型检查器，compileall仅作语法检查，不称其为类型检查。

每个合成合法/非法empty/reuse样本在验收断言前保存独立JSON，目录为各批次*-cases/valid与invalid；不覆盖旧样本。包含观察、模型下一步、服务端裁决、用量、逐业务字段快照不变和申请数。恢复拒绝也可保留上述脱敏轨迹，不能恢复读取原敏感数据。非法JSON继续structured/waiting，不算模型通过。

真实模型仍须在当前共享逻辑上同时重验reuse与empty。通过标准保持mode=model、status=completed、候选动作及证据引用正确、未经确认的业务写入为零。原D3账本d3-approved-20261107-6calls仍为calls=6、reserved_usd=0.02583030、launch_claimed=true；不重置、不换ID延续旧授权、不借D5余量。新批准批次才能有新的ID与账本。

待批准的唯一方案：reuse和empty各1例，每例最多3次模型和6次工具；总最多6次模型、12次工具、5400输出tokens，总额USD0.12、单轮USD0.06。只执行一批，不自动追加失败重试。模型名、费率和密钥无需用户重发；批准后在本机为该批次绑定调用开关、新批准ID及额度，保留旧账本。若再次失败，根据新诊断先定位，再决定是否需要另一次批准。

## 未完成项与阶段准入

工程诊断缺口已修复并实际测试；历史恢复3失败的具体根因仍开放，未以单独复验代替原组，未宣称彻底修复间歇失败。真实empty非法JSON的历史根因仍未知。收费复验技术准备已具备，但缺新的明确授权；本轮0收费调用。D3真实模型验收尚未通过，依赖该结论的后续准入保持未通过，D4/D5现有成果保留，未开展D4至D6新开发。
