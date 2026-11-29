# 采购助手 P0 验收，2026-11-20

结论：11 月 20 日交接单中的 P0 通过隔离验收。此结论适用于当前工作区构建，不代表演示部署已经更新。P1a、P1b 和 P2 不在本次范围内。

| 验收条件 | 实测结果 |
| --- | --- |
| 登录与目录故障 | Edge 独立上下文使用 `emp`、`lead` 成功登录，并核对角色能力。后端专项覆盖错码、停用、连接池关闭与目录不可用；前端组件测试核对 503 提示、临时 token 清理与非 JSON 401。 |
| 员工本人预演与探针 | 真实启动探针读取 `/readyz`，使用 `emp` 为自己预演 1 席 `ci-seat`，待确认金额 5500 分。预演前后比对完整 MockCorp 快照，订单和余额不变。启动后的状态命令也改为检查 `/readyz`。 |
| v1→v2 后预演失败及丢包 | Edge 在 v2 拦截首次预演响应并注入 503。第二次请求到达真实后端并成功写入，浏览器丢弃成功响应；第三次用同一 `proposal_key` 取回方案。三次请求使用同一个键，只有一份持久化方案，输入仍在。后端另有真实路由的供应方预演失败测试。 |
| 双标签版本冲突 | 第二个标签从 v1 写入时，服务端已到 v3，返回 409。页面保留输入，禁止继续写；用户读取对方已生成的方案，再点击保存，到达 v4。数据库回读轮次版本为 `[1, 2, 4]`，无提交记录、无供应方状态变化。组件测试另核对重读失败仍不能写。 |

## 可复核证据

所有日志位于 `../tmp/p0-closeout-evidence/`。变更前工作区源文件（不含忽略项、密钥或数据库）的快照为 `baseline.zip`，SHA-256 为 `6f21d6ff524b37a74b25e844a0c3506d14dd9ed57b2a680c33ebea976e042e58`。未提交或推送 Git 变更。

- `red.log`：修复前，409 后“保存本轮需求”仍可点击，新增断言失败。
- `build-final.log`、`vitest-final.log`：`vue-tsc --noEmit` 与生产构建通过；36 个前端测试文件，269 项通过。
- `backend-browser-final.log`、`p0-junit.xml`：最终随机 PostgreSQL 库中，认证/预演、恢复契约及 Edge 跨标签测试共 35 项通过。验证器执行 `head → base → head` 并清理自有库。新增浏览器脚本通过 `node --check`，本次修改的 Python 文件通过 Ruff。
- 复跑入口：在不含 `.env` 的源码副本中构建前端，连接专用验证 PostgreSQL、Redis，回环地址绕过系统代理；运行 `python -m scripts.verify_integration tests/test_p0_auth_preview.py tests/test_p0_assistant_version_recovery.py tests/p0_procurement_browser.py -q`。需要本机 OPA、Node 和 Playwright 对应浏览器。

保留了两次环境失败的记录：`backend-first.log` 中本机 OPA 健康查询经系统代理返回 502；`integration-browser.log` 中 Playwright 无法使用系统临时目录。最终运行仅在测试进程中配置回环直连，并使用该次测试自己的浏览器临时目录。没有重启演示环境，也未据此推定历史演示现场两次 503 的确切原因。
