# Issue tracker: GitHub

CaseFlow 工单与待发布规格归入 `HZR0912/caseflow` 的 GitHub Issues。技能要求“获取工单”时用 `gh issue view <编号> --repo HZR0912/caseflow --comments` 读取讨论，并用不带 `--comments` 的命令读取正文。查询待处理工单用 `gh issue list --repo HZR0912/caseflow --state open`，需要时加 `--label`。

技能要求“发布规格”或“拆票”时，先整理草案；仅在用户明确授权创建 Issue 后发布。创建 PR 也须单独获得明确授权。首次发布前用 `gh repo view --json nameWithOwner` 核对目标，并在写命令中明确指定 `--repo HZR0912/caseflow`。

拆票时用 GitHub 子工单表示任务归属，用原生阻塞关系表示先后依赖；所有阻塞工单关闭后才可开始。关闭工单前先以评论记录处理结果和验证证据。标签按[分类表](triage-labels.md)使用。

PRs as a request surface: no.
