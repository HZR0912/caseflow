# D4 验收报告

日期：2026-11-08（Asia/Shanghai）  
结论：**D4 通过**。D4 必需功能、预算约束、四个真实模型样本、真实模型参与的采购/复用浏览器闭环及相关回归均通过。下一项为 **D5 入职助手验收**。

## 1. 执行与修复

已核对 Git 工作区、迁移 head（0034_onboarding_batches）、D3 r5 真实模型证据和 D4 历史报告。D3 r5 的 empty/reuse 同批 2/2 通过，因此没有把旧报告的历史状态用于阻止 D4。

保留统一台账 tmp/d4-20261107/model-call-budget.json，预算 ID 为 d4-fee-capped-20261107-group1。本轮结束时累计 48 次调用，累计预留 USD 0.23747670，上限 USD 0.24，单轮 USD 0.06，剩余 USD 0.00252330。max_calls=null 只移除了历史 12 次调用限制；调用前预留、原子锁、原子写入、重启续算、失败调用保留预留和费用上限均保留。

直接相关修复：

- D4 model smoke 的首个目录查询固定为空查询，避免重复查询耗尽应用三次调用上限。
- 采购结论必须包含 procurement_goal，facts=[]，候选只能引用当前 observations/evidence refs。
- 新增统一 D4 费用台账适配器和脱敏调用记录，失败请求保留预留费用。
- 新增真实模型浏览器测试及 model_suggest/prepare_model 流程，模型 draft 进入采购方案表单；确认前没有 proposal/confirmation/submission 写入。
- 仅修正 D4 证据脚本的静态格式和 UTF-8 日志输出；未修改共享 D3 schema、观察协议或历史迁移。

## 2. 验收矩阵

| 验收要求 | 对应测试 | 证据 | 结果 |
|---|---|---|---|
| low、high、two_lines、reuse、expired、price、partial | tests/d4_browser_acceptance.py | tmp/d4-20261108/d4-structured-final.log；页面目录见下 | 7 passed；保留报价 5 秒断言 |
| proposal/preview/compile、版本确认、稳定键、重复提交与旧版本保护 | D4 浏览器脚本及 API 断言 | 各场景 d4-*/network-and-result.json、page.png、API/worker/supplier 日志 | 通过；确认前零业务写入 |
| 低额经理审批；高额经理后独立财务审批；经理未完成时 worker 不支付 | D4/P7 procurement integration | high/two_lines/partial verification.json 与 worker 日志 | 通过 |
| order、逐人 seat、ledger、receipt、双界面投影一致 | D4 浏览器核验 | 各场景 verification.json、MockCorp receipt 查询、worker 日志 | 通过；最终 succeeded/delivered |
| 过期、变价、部分交付及 P7 修正边界 | expired/price/partial 与 P7/P8 回归 | 对应 verification.json 与回归日志 | 通过 |
| D4 预算、旧 12 次限制、并发和失败不退款 | tests/test_d4_budget.py | tmp/d4-20261108/unit-budget.log；统一台账 | 19 passed |
| 原 D4 model smoke：两目标 × 空库存/复用许可 | tests/d4_model_smoke.py | tmp/d4-model-rerun-20261108b/；tmp/d4-model-rerun-20261108c/ | 最终 4/4 通过；mode=model、status=completed、usage known |
| 真实模型采购浏览器闭环 | tests/d4_model_browser.py | tmp/d4-final-20261108-r1/model-evidence/goal1-empty.json、goal2-empty.json；tmp/p5-browser/p7-7237b2a77b、p7-40d1c86416 | 2/2 通过 |
| 真实模型复用浏览器闭环 | tests/d4_model_browser.py | tmp/d4-final-20261108-r2/model-evidence/goal1-reuse.json、goal2-reuse.json；tmp/p5-browser/p7-25e0c4248b、p7-47aeebee98 | 2/2 通过 |
| D2/D3/D4/P7/P8及必要D5回归 | 集成回归集合 | tmp/d4-20261108/regression.log | 220 passed，1 个既有 warning |
| 前端类型检查、单元测试和构建 | npm test；npm run build | tmp/d4-20261108/front-tests-r2.log；front-build.log | 24 文件、149 tests passed；vue-tsc 与 vite build 通过 |
| D4 相关 Python 静态检查与格式 | ruff 针对 D4 文件 | tmp/d4-20261108/lint.log；format.log | 通过 |

最终七个确定性页面目录：

- low：tmp/p5-browser/p7-8a13d63e96
- high：tmp/p5-browser/p7-5fd360ba61
- two_lines：tmp/p5-browser/p7-4f9527eb4c
- reuse：tmp/p5-browser/p7-95d4f1e632
- expired：tmp/p5-browser/p7-fbb3e2b268
- partial：tmp/p5-browser/p7-b6ba30dfaf
- price：tmp/p5-browser/p7-e701c51845

## 3. 真实模型证据

实际 provider/model 为 deepseek/deepseek-flash。四个最终浏览器样本均为 mode=model、status=completed、usage.known=true，每例 3 次模型调用、2 次只读工具调用，finish_reason 均为 stop，protocol 均为 validated。

空库存两例最终候选为 request_quote，引用 catalog 完整观察和 licenses 完整空观察。复用两例最终候选为 reuse_license，引用真实可复用许可条目 e2.0。所有候选 executable=false 且要求显式方案确认。

模型结果没有直接写入业务。浏览器证据记录了 model_suggest 返回、prepare_model 将 procurement_draft 填入方案字段、报价/复用预演、用户确认和后续审批执行。四例最终申请均 succeeded；采购例产生真实订单/receipt，复用例产生复用 seat 且没有新订单。

失败证据保留：初始 empty 因重复目录查询耗尽三次调用上限；修复后一次 reuse 因不可解析 user fact 被安全拒绝，未产生业务写入。之后完成最小修复、确定性回归和最终 4/4 API smoke、4/4 浏览器复测。失败目录未改写。

## 4. 指纹、静态检查与边界

最终模型浏览器证据：

- Git HEAD：8c1339d1a0f7e08d51340d28680e9dde09d3411a
- source_sha256：54069afa5f15a5c422a52fe956e425f7bdad632db4a2f31c5e2fefdb4e657c14
- workspace_diff_sha256：d812ef720defdcb141721c1b69b64222783fc84eda388f3c61451690e48e13ad
- 配置文件哈希（仅哈希）：0c0c05875760f251c567654b854b4507f8e929f37880d680da0c36d39884717e

全仓库 ruff check . 仍报告历史 docs/review_probes/test_d3_evidence_review_20261106.py 的 12 个既有问题；本轮没有修改该 D3 review probe。D4 直接相关文件的 ruff check 和 format check 均通过。

所有业务均运行在隔离 PostgreSQL、Redis、OPA、API、worker 和 MockCorp 测试服务中；未操作真实企业业务，未保存密钥、原始敏感信息或隐藏推理内容。D4 通过后停止模型调用。

