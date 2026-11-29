# 既有真实浏览器最终回归，2026-11-18

结果：冻结包 `index-BBXB5zWi.js` 上 **21 项全部通过，0 失败、0 错误、0 跳过**。五组各执行一次，退出码均为 0，均有独立 PostgreSQL 测试库创建、迁移及删除标记。D2/D4/D5/D6/D8 只使用指定隔离环境；未重跑 D3，未重复本轮 C3/C6 专项。未更改产品、浏览器验收源码或前端产物。

执行时间：2026-11-18 12:48:15 至 13:15:53（上海时间）。各组启动前共用同一冻结快照，每组结束后逐文件核对，三份前端产物散列均未变。`index-BBXB5zWi.js` 的 SHA-256 为 `f6537cd26e8fcd33624247132070c932e02810f8ad1080f9acb78c4e021c5e21`。

## 范围

原计划 C3、C4、C5 章节累计覆盖 D2、D3、D4、D5、D6；本轮沿用其中 D2、D4、D5、D6 的既有用例，包含 C6 后加入 D5 的入职续办用例。主控已完成 D3（6 项通过，未在本批复验）；Archimedes 负责的本轮 C3/C6 专项页面不纳入本批。D6 使用 C5 记录实际运行的 `tests/d6_deterministic_browser.py`。

| 组 | 通过 / 选中 | pytest 用时 | 原始日志 |
| --- | ---: | ---: | --- |
| D2 | 1 / 1 | 24.16 s | [D2](../tmp/final-legacy-pages-20261118/run-01/d2/pytest.log) |
| D4 | 7 / 7 | 391.71 s | [D4](../tmp/final-legacy-pages-20261118/run-01/d4/pytest.log) |
| D5 | 6 / 6 | 410.30 s | [D5](../tmp/final-legacy-pages-20261118/run-01/d5/pytest.log) |
| D6 | 4 / 4 | 591.17 s | [D6](../tmp/final-legacy-pages-20261118/run-01/d6/pytest.log) |
| D8 | 3 / 3 | 193.34 s | [D8](../tmp/final-legacy-pages-20261118/run-01/d8/pytest.log) |

全部 21 个精确 ID、逐项 JUnit 状态、浏览器证据路径及批次日志散列见 [selections](assistant-legacy-pages-selections-2026-11-18.json)。原计划 C6 第 688–690 行和 `c6-verification-2026-11-17.md` 的基线与最终回归选择一致；D8 仅执行以下三项，均通过：

```text
tests/d8_browser_acceptance.py::test_unknown_accepted_order_original_key_recovery_pages[deterministic]
tests/d8_browser_acceptance.py::test_partial_delivery_remaining_correction_pages[deterministic]
tests/d8_browser_acceptance.py::test_restart_closed_page_and_two_tabs_original_idempotency
```

## 隔离和证据

冻结确认后，以 `tmp/final-legacy-pages-20261118/run.ps1` 顺序执行 D2、D4、D5、D6、D8，每组只调用一次 `python -m scripts.verify_integration`。PostgreSQL 固定到 `127.0.0.1:55942/postgres`，由验证入口逐组创建独有 `caseflow_verify_*` 数据库、执行 `head → base → head` 并删除该库；Redis 独占 `redis://127.0.0.1:55943/6`，沿用既有浏览器夹具的专用队列。测试使用真实 Edge 和本机隔离 API、OPA、worker、MockCorp，没有调用外部供应方，也没有使用演示库或操作容器。

真实模型调用为零。模型提供方配置为 `[]`，助手默认模型关闭，DashScope 密钥置空，观测上报关闭。D6 保留原有 `ScriptedModel` 和 `test_model` 断言；用例内部开放模型入口供替身使用，提供方列表始终为空，[本轮独立账本](../tmp/final-legacy-pages-20261118/run-01/d6/d6-unpaid-budget.json)记录 `calls=0`、`reserved_usd=0`，没有付费尝试记录。测试进程禁用 dotenv 配置来源，文件访问守卫拒绝打开 `.env`。D8 的 `real_model` 参数均未执行。守卫和证据目录重定向仅作用于本轮进程，未改业务响应或既有断言。

各组保留 `pytest.log`、`pytest.xml` 和 `run.json`；浏览器截图、网络记录及服务日志以 `pytest-node.txt` 对应到用例。汇总时重新核对了五组日志、JUnit 和前端清单的 SHA-256。首次启动前路径检查把脚本误定位到 `dist/assets/`，因产物实际在 `dist/` 根目录而停止，未启动验证入口、数据库或浏览器。确认 `index.html` 的 URL 由服务挂载到 `dist/` 根目录后启动正式批次。无用例失败或复跑。

时间边界：D5 `future` 的证据显示入职日为 2026-11-20，比上海业务日期晚两天，待生效场景通过。D6 `temporary_access` 在上海时间 13:11:46.578052 按真实时钟到期，[用例证据](../tmp/final-legacy-pages-20261118/run-01/d6/tmp/p5-browser/d6-model-temporary_access-a248a96dce/verification.json)记录一条 `code.revoke_member` 回收收据（HTTP 200），重放后收据不变。D4 `expired` 使用本地 MockCorp 的时钟偏移验证报价过期。未观察到日期错配或超时失败；本批未覆盖上海午夜跨日。报告只依据已有日志确认五个临时库已删除；未再连接数据库或 Redis，也未检查或执行共享服务清理。
