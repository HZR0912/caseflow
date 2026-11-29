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

提交锁与幂等恢复：事务内先取业务键锁再锁父单；恢复 `GET` 先非阻塞探测写锁（持锁返 409），只在写前明确拒绝时释放键，新提交结果读取失败转 503。前端各写入口共用同一写前拒绝判定与非明文请求指纹，不在只读查空时删键，也不阻断同请求原键重试。
例：[行锁窗口与提交后 503 恢复](../../tests/test_t14_paid_allocation_integration.py)，`test_recovery_during_parent_row_lock_preserves_attempt_and_recovers_unique_batch`、`test_post_commit_drive_409_preserves_committed_batch_for_recovery`；[四入口写前拒绝与同指纹跨刷新重试](../../apps/web/tests/t14-paid-allocation.test.ts)，`ordinary create %i %s releases the key for a new confirmed quote`、`legacy T13 refusal clears the quote; uncertain=%s controls key retention`、`refund %s handles a re-confirmation with the correct key`、`explicitly retries an unreachable POST after reload only for the same UTF-8 fingerprint`。

跨阶段账号与收据校验：付款收据与现况比对须同时核对币种；多批去重按员工身份而非仅按供应方账号；worker 执行绑定前须在当前连接重查该员工唯一有效账号映射。
例：[币种校验、换账号去重与执行前重查](../../tests/test_t14_paid_allocation_integration.py)，`test_order_currency_is_proven_and_current`、`test_person_cannot_receive_another_seat_by_changing_accounts`、`test_worker_rechecks_all_eligible_links_before_binding`、`test_projection_refuses_conflicting_historical_assignment`。

对象动作投影与目录边界：在申请详情顶层投影 `can_check_allocation`、`can_revise`、`refundable_orders`，保持 T14 的 `allocation_scope` 精确契约。收件人显示名沿用 `/v1/procurement/people` 的目录可见性；退款投影、创建及供应方锁内执行共用收据与币种校验，保留 P7 按顺序部分退款及已提交结果重放。
例：[T15 对象动作、目录和退款回归](../../tests/test_t15_allocation_unknown_verification_integration.py)，`test_r12_can_check_allocation_matches_object_authority`、`test_r15_can_revise_projection_matches_backend_eligibility`、`test_r21_allocation_recipient_name_requires_current_directory_visibility`、`test_r21_refund_rejects_currency_drift_at_every_boundary`、`test_r20_sequential_partial_refunds_succeed_after_verified_not_committed`、`test_r15_pending_standalone_reuse_blocks_original_refund_and_preserves_replay`。

真实策略撤权与浏览器隔离：通过 OPA HTTP 接口安装唯一命名的真实策略模块，对指定对象注入拒绝，并在 `finally` 删除模块。向浏览器工具传入显式的操作系统环境变量白名单，按 ADR-0042 核对负载的精确键集后再写证据。审查前先运行 `python -m scripts.verify_procurement_batch2 --hygiene` 和 `python -m scripts.verify_procurement_batch2 --suites --only t15-api t15-edge` 等受影响分组，再进行一次完整的冻结回归。
例：[供应方读取后重验父单权限](../../tests/test_t15_allocation_unknown_verification_integration.py)，`test_r19_allocation_check_rechecks_parent_action_after_provider_read`；[T15 浏览器验收](../../tests/t15_allocation_unknown_browser.py)，`test_read_only_allocation_verification_in_edge`。

人工结案：写路径先取连接，完成冷初始化并释放初始化锁后再做 OPA 授权；已决关口的原键重放先于结案守卫，保留原权限与到期校验；无 `.env` 浏览器副本须同步 `data/policies`。
例：[T16 授权与重放回归](../../tests/test_t16_manual_closure_integration.py)，`test_manual_close_authorizes_after_cold_initialization_wait`、`test_closed_batch_replays_committed_decision_without_effects`；[T16 浏览器验收](../../tests/t16_manual_closure_browser.py)，`test_manual_closure_preserves_partial_delivery_in_edge`。

结案后补记回执：详情动作 `can_check_late_receipts` 在会话锁外按 `request_id` 查 `approval.resolve`；仅当原订单、收件人与分配动作三者均匹配时补记，冻结快照 `closure_snapshot` 不可变，缺失 `delivered_at` 时保持为空且不以 `received_at` 替代；同回执并发重入去重，绝不重开待办或写入供应方。
例：[T17 迟到回执集成回归](../../tests/test_t17_late_receipt_integration.py)，`test_late_receipt_counts_third_seat_without_reopening_or_supplier_writes`、`test_late_receipt_rejects_unclosed_and_unmatched_evidence`、`test_late_receipt_deduplicates_during_contention_and_preserves_unknown_time`、`test_late_receipt_rechecks_live_opa_and_redacts_hidden_batch`；[T17 浏览器验收](../../tests/t17_late_receipt_browser.py)，`test_late_receipt_edge_side_by_side_readback`。
