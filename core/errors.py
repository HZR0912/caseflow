"""共享的错误类型。

`ApprovalError` 是 CaseFlow 各服务共用的 HTTP 语义异常（status + detail）。
放在独立模块是为了打破 `core.graph.approval_service` 与 `core.memory.organization`
之间的循环导入：组织范围解析需要抛出同类错误，但组织模块不应反向依赖审批服务。
`core.graph.approval_service` 继续 re-export 本类型，旧导入路径保持不变。
"""

from __future__ import annotations


class ApprovalError(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail
        super().__init__(detail)
