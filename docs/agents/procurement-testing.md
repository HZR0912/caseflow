# 采购测试与审查

草稿或预览：从正式命令找出共同的只读资格判断，两个入口调用同一实现；正式提交仍须在原锁内复验。用同一张异常原单分别走两个公开入口，核对拒绝原因和无业务副作用。
例：[双入口异常收据回归](../../tests/test_t12_revision_integration.py)，`test_unproven_order_blocks_draft_and_revision`。

跨单指代：先说明本次动作必须唯一确定的是申请还是商品。通过真实会话提交父单和后继单，使两个编号确实关联到同一会话。在页面分别输入改量和明确另办的需求，核对提示、草稿归属、申请数和账本。
例：[父子同会话浏览器验收](../../tests/batch1_procurement_browser.py)，`test_t12_followups_with_linked_parent_and_child`。

保存后重读：新字段先走真实写入接口并 GET 回读；页面测试把实际发送的轮次追加到历史，再重开页面核对目标、原因和按钮状态。
例：[助手轮次回读](../../tests/test_t13_revision_payment_integration.py)，`test_assistant_turn_round_trips_revision_payment_proof`；[页面重开](../../apps/web/tests/assistant-send-confirm.test.ts)，`重新读取后仍阻止同一超限修订预演`。

旧调用兼容：变更公共命令前，先写明缺省字段、部分引用和原键重放各应返回什么；用不同订单编号构造部分引用，不以商品相同代替订单相同。
例：[同商品多订单的部分引用](../../tests/test_t13_revision_payment_integration.py)，`test_legacy_review_counts_each_reused_order_for_same_item`。

核对期间原单变化：用独立 worker 在页面核对后推进原单，分别验证仍可继续和必须停止的分支；在员工下一次确认前，比对原单与账本。
例：[付款前打开修订的浏览器验收](../../tests/t13_revision_payment_browser.py)，`test_review_open_before_payment`。
