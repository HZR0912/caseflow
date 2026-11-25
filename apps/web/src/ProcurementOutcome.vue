<script setup lang="ts">
defineProps<{ result: any }>();
const labels: Record<string, string> = {
  delivered: "已按回执完成交付",
  partially_delivered: "部分交付，需合法补正",
  purchased_unassigned: "已付款，尚未分配",
  awaiting_purchase_or_reuse: "等待采购或复用",
  awaiting_refund: "等待退款",
};
</script>
<template>
  <section v-if="result" aria-label="真实采购交付">
    <h3>{{ result.status === 'partially_delivered' && result.pending_seats != null ? '部分席位已交付' : labels[result.status] || "交付状态待核对" }}</h3>
    <p v-if="result.expected_seats !== undefined">
      已交付 {{ result.delivered_seats }} / {{ result.expected_seats }} 席<span v-if="result.pending_seats != null"> · 待交付 {{ result.pending_seats }} 席</span>
    </p>
    <p>
      订单：{{
        [
          ...(result.orders || []),
          ...(result.retained_orders || []).map((o: any) => o.order_id),
        ].join("、") || "尚无已证实订单"
      }}
    </p>
    <ul>
      <li v-for="d in result.deliveries || []" :key="d.receipt_key || d.step_id">
        使用人 {{ d.person_id || "未知，需核对" }} · 席位 {{ d.seat_id }} · 收据
        {{ d.receipt_key }}
      </li>
    </ul>
    <ul v-if="result.retained_seats?.length">
      <li v-for="seat in result.retained_seats" :key="seat.seat_id">
        保留原交付 · 使用账号 {{ seat.identity_user_id }} · 席位
        {{ seat.seat_id }} · 原收据 {{ seat.receipt_key }}
      </li>
    </ul>
    <p v-if="result.unknown_steps?.length">
      存在结果未知步骤，必须按原键核对：{{ result.unknown_steps.join("、") }}
    </p>
    <p v-if="result.status !== 'delivered'">
      未报告办理成功。请到原申请查看等待原因和补正入口。
    </p>
  </section>
</template>
