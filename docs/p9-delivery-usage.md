# P9 隔离交付与演示

本说明对应当前工作区增量；验收结果另见日期化报告。不要将历史 P0–P8 数字当成本轮证明。

## 准备与启动

需 Python 3.12、uv、Node、真实 OPA 与 PostgreSQL/Redis。先执行 `uv sync --frozen --extra dev`，
在 apps/web 执行 `npm ci`、`npx playwright install chromium`、`npm run build`。Windows 页面测试
使用已安装 Edge；Linux 使用 Playwright Chromium。OPA 可执行文件须在 PATH。

在本工作站复用已有隔离 PG 15432、Redis 16379，不运行原业务 Compose，不操作原 worker。
其他机器可执行 `docker compose -f docker-compose.verify.yml up -d --wait` 启动独立依赖；
端口已占用时先查明拥有者，不能停止其他项目。该文件不含原业务卷和迁移启动动作。

```powershell
$env:DATABASE_URL='postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres'
$env:REDIS_URL='redis://127.0.0.1:16379/0'
$env:PLANNING_PROVIDERS='[]'
uv run python -m scripts.p9_demo --list
uv run python -m scripts.p9_demo --ids A02 A04 O01 M07 U01 U02 --output tmp/p9-pages-new
uv run python -m scripts.p9_demo --ids R01 R02 R03 M01 M03 M04 M05 M06 S03 S04 S06 --output tmp/p9-faults-new
```

这些命令只通过 verify_integration 创建随机 caseflow_verify_*，执行 head→base→head，
退出时删除本批自己的数据库。测试进程创建合成组织/多角色与初始资源，随后通过实际业务
入口操作；不把手工写业务终态当成通过。API、worker、OPA 和供应方进程由测试管理。
MCP 是 worker 通过 SDK initialize/list_tools/call_tool 启动的独立 stdio 服务进程；
报价 HTTP 不算 MCP。页面脚本不拦截业务响应。桌面与移动截图留在 tmp/p5-browser 下。

若要部署现有 app profile，API、worker、MockCorp 必须使用同一构建、数据库、OPA、
EXECUTION_ENCRYPTION_KEY、服务身份和授权密钥；设置 MOCKCORP_TRANSPORT=mcp_stdio，
或合并 docker-compose.mcp.yml（仅配置叠加，不是验证库入口）。
加密密钥变更会影响历史计划解密，应按独立迁移方案处理。首次迁移先完成，再启动 API/worker。
本轮验收不运行此生产部署命令，也不证明真实供应方部署已完成。

## 如何读取证据

selection.json 记录矩阵、节点和命令；run.log 保留迁移和完整成败；results.xml 是测试结果。
evidence 下是合成租户调用测试前后白名单资源、数量、金额、关口和审计摘要。并非每个旧测试
都使用 closed fixture，因此无导出文件的用例须查其原生证据和断言，不能推断没有资源。
worker 日志包含 mcp_initialized/mcp_tool_completed 才能声明该路径使用 MCP。

矩阵条目可能映射一组测试，不能只选其中成功项。跳过、失败、未运行均不算通过；资源集合
须结合业务断言判断，例如账号保留、原仓库成员不变、订单与扣款唯一、退款只追加一次。
规则和组件测试使用替身，不作为真实传输证明。真实模型解析使用独立 live_model 协议，
本说明的 PLANNING_PROVIDERS=[] 不产生模型质量结果，也不访问付费模型。
另有显式 `uv run python -m eval.p9_model --live --output tmp/p9-model-new.json`，
使用已配置模型、最多一次真实请求、512 输出 tokens，只对合成入职样本做字段解析。
原始模型字段与融合后的字段分别断言；回退到规则不能通过模型质量项，不写供应方。

## 声明范围

MockCorp 支持身份/邮箱、仓库成员及负责人、工单转交、软件席位、可信目录报价、订单、
收据与追加账务；支持受控故障、原键对账、版本冲突和有限恢复。四系统不是全局原子事务。
现行制度为 access-control@2026.3、procurement-seat@2026.3，以及 preview-read@2026.1；
历史版本保留供已冻结计划引用，制度解释不能替代结构化阈值和 OPA。

尚未接入真实 HRIS/SSO、GitHub/GitLab、Jira、财务支付及 SaaS 商业供应商。离职不包含
劳动合同/工资/社保/实物资产；采购限受支持 CNY 软件席位，不包含实物物流或通用多币种。
未知订阅续费、已开通许可退款争议、受保护服务账号及无法证明归属的历史资产需要明确人工
处理；有候选联系人不等于已创建外部工单。P5 单次人员申请一人，多人采购通过聚合需求关联。
