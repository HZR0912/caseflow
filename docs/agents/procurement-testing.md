# 采购测试与审查

草稿或预览：从正式命令找出共同的只读资格判断，两个入口调用同一实现；正式提交仍须在原锁内复验。用同一张异常原单分别走两个公开入口，核对拒绝原因和无业务副作用。
例：[双入口异常收据回归](../../tests/test_t12_revision_integration.py)，`test_unproven_order_blocks_draft_and_revision`。

跨单指代：先说明本次动作必须唯一确定的是申请还是商品。通过真实会话提交父单和后继单，使两个编号确实关联到同一会话。在页面分别输入改量和明确另办的需求，核对提示、草稿归属、申请数和账本。
例：[父子同会话浏览器验收](../../tests/batch1_procurement_browser.py)，`test_t12_followups_with_linked_parent_and_child`。
