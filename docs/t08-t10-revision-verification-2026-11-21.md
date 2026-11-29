# T08-T10 关联申请修订复验

## 用户问题与可用流程

关联采购工作台同时显示当前会话的采购草稿和已有申请详情时，点击“修改并重新报价”不得把已有申请内容写入会话草稿，也不得把后续提交路由到会话草稿提交接口。已有申请仍通过原采购修订接口创建后继版本；会话草稿继续由其 conversation ID 和服务端版本管理。

## 修改与契约

`apps/web/src/ProcurementWorkspace.vue` 为已有申请增加独立修订态，保存修订用途、费用归属、商品行和增量说明。修订态的报价、金额计算和提交使用原采购路径 `/v1/procurement/requests/{request_id}/revise`。只有非修订态才进入 `/v1/assistant/conversations/{conversation_id}/procurement-workspace/{quote,submit}`。原会话的 `purpose`、`lines` 和增量说明不会被 `revise()` 改写，修订失败也不会污染会话草稿。

`apps/web/tests/procurement-workspace-draft.test.ts` 增加定向 UI 用例：先编辑未保存的会话用途，再打开已有申请并执行修订；用例核对报价和提交的 HTTP 路径、修订请求体中的旧申请用途，以及返回工作台后仍保留未保存的会话用途。

## 复现、失败、复验

红测：

```text
npm.cmd test -- tests/procurement-workspace-draft.test.ts -t "revises another request"
```

初始红测日志：`tmp/batch1-20261121-000559/t08-t10-20-revision-ui-red.log`，退出码 1，SHA256 `51107E38E65E40355A807F97110A9E49B04966B4B40A266AD9AD9AE0F33B685D`。该次断言要求关联申请详情隐藏会话草稿区，失败点是页面仍允许同屏显示两类数据，未直接代表本项根因；随后将验收断言收紧为实际请求路径和会话草稿保留，未把该日志作为根因证明。

定向复验：退出码 0，1 passed，5 skipped。用例直接核对修订报价和提交未调用工作台接口，且修订完成后未保存的会话用途仍在。日志：`tmp/batch1-20261121-000559/t08-t10-23-revision-ui-green.log`，SHA256 `324804936EE2400C61096F006E751AFA76976FC38CBC00FE69DF121BF7B35FF3`。

文件回归：退出码 0，6 passed。日志：`tmp/batch1-20261121-000559/t08-t10-25-revision-ui-regression.log`，SHA256 `4547A21A80F7FF0783251DFA22F88DAD7CA1A1DD058419B7C229C5A0174095A4`。

类型检查与生产构建：退出码 0，`vue-tsc --noEmit` 和 Vite build 均通过。日志：`tmp/batch1-20261121-000559/t08-t10-24-revision-build.log`，SHA256 `2B68ABE1664A505165E5B3EDB0228440A9E62F555A5392C085C70F8830ED7F30`。

## 真实与替身边界

本次用例使用 Vue Test Utils 和确定性的 API 替身，真实验证了组件公开交互、状态隔离和请求路径；没有调用真实数据库、供应商、OPA、浏览器或付费模型。HTTP 集成、工作台并发隔离和入口重试项沿用本批次已有日志，入口重试项不在本次修改范围。

## 未完成项与下一阶段依赖

本次未运行全仓测试、真实浏览器双视口验收或真实供应商调用；集中 full test、全量 review 和提交由主代理负责。工作区存在其他代理和用户的既有未提交修改，本次未清理、未回滚，也未提交。
