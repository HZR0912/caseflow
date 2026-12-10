<script setup lang="ts">
import { computed } from 'vue';
import { fmt, manualClosureCounts, manualClosureLabel, type ManualClosure } from './workflow';

const props = defineProps<{ result?: any; manualClosure?: ManualClosure; closed?: boolean }>();
const authority = computed(() => {
  const result = props.result;
  return result && ['historical_deliveries', 'current_holders', 'allocatable_remaining'].some((key) => Object.hasOwn(result, key)) ? result : null;
});
const holderStatus: Record<string, string> = { inactive: '席位已停用', not_visible: '当前持有人不可见', unverified: '当前持有人未核实' };
const labels: Record<string, string> = {
  delivered: "已按回执完成交付",
  partially_delivered: "部分交付，需合法补正",
  purchased_unassigned: "已付款，尚未分配",
  awaiting_purchase_or_reuse: "等待采购或复用",
  awaiting_refund: "等待退款",
};
</script>
<template>
  <section v-if="manualClosure" aria-label="真实采购交付">
    <h3>{{ manualClosureLabel }}</h3>
    <p>结案原因：{{ manualClosure.reason }}</p>
    <p>结案人 {{ manualClosure.actor }} · {{ fmt(manualClosure.closed_at) }}</p>
    <p>{{ manualClosureCounts(manualClosure) }}</p>
    <p>原订单：{{ manualClosure.orders.join('、') || '尚无已证实订单' }}</p>
    <ul aria-label="结案席位">
      <li v-for="(seat, index) in manualClosure.seats" :key="index">
        {{ seat.display_name || seat.person_id || '未确认使用人' }} · {{ seat.status === 'delivered' ? '已交付' : '结案时未核实' }}
        · 商品 {{ seat.item_id }}<template v-if="seat.order_id"> · 订单 {{ seat.order_id }}</template>
        <template v-if="seat.batch_request_id"> · 批次 {{ seat.batch_request_id }}</template>
      </li>
    </ul>
    <ul v-if="manualClosure.late_receipts?.length" aria-label="结案后补记回执">
      <li v-for="(item, index) in manualClosure.late_receipts" :key="item.seat_id == null ? index : `${item.order_id}:${item.seat_id}`">
        {{ item.display_name || item.person_id || '已脱敏接收人' }} · 席位 {{ item.seat_id ?? '已脱敏' }}
        · 商品 {{ item.item_id }} · 订单 {{ item.order_id }}<template v-if="item.batch_request_id"> · 批次 {{ item.batch_request_id }}</template>
        <div>交付时间：{{ item.delivered_at ? fmt(item.delivered_at) : '未知（未以回执接收时间替代）' }}</div>
        <div>回执接收时间：{{ fmt(item.received_at) }}</div>
      </li>
    </ul>
  </section>
  <section v-else-if="result" aria-label="真实采购交付">
    <h3>{{ closed ? manualClosureLabel : result.status === 'partially_delivered' && result.pending_seats != null ? '部分席位已交付' : labels[result.status] || "交付状态待核对" }}</h3>
    <p v-if="!closed && result.pending_verification?.length">
      已交付 {{ result.delivered_seats }} / {{ result.expected_seats }} 席
      · 待核对 {{ result.pending_verification_seats ?? result.pending_verification.length }} 席<span v-if="result.pending_seats != null"> · 待指定 {{ result.pending_seats }} 席</span>
    </p>
    <p v-else-if="result.expected_seats !== undefined">
      已交付 {{ result.delivered_seats }} / {{ result.expected_seats }} 席<span v-if="!closed && result.pending_seats != null"> · 待交付 {{ result.pending_seats }} 席</span>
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
    <template v-if="!closed && result.pending_verification?.length">
      <ul aria-label="待核对接收人">
        <li v-for="item in result.pending_verification" :key="`${item.batch_request_id}:${item.step_id}`">
          {{ item.display_name || item.person_id }}待核对 1 席 · 商品 {{ item.item_id }} · 批次 {{ item.batch_request_id }}
        </li>
      </ul>
      <p>待核对席位不计入已交付或可分配席位。查询不会重发分配。</p>
    </template>
    <ul v-if="result.allocation_verifications?.length" aria-label="核对结果">
      <li v-for="item in result.allocation_verifications" :key="`${item.batch_request_id}:${item.step_id}`">
        {{ item.display_name || item.person_id }} · {{ item.outcome === 'verified_delivered' ? '核实成功（已转入已交付）' : '核实未成功（原分配未提交）' }} · 批次 {{ item.batch_request_id }}
      </li>
    </ul>
    <p v-if="!closed && result.unknown_steps?.length">
      存在结果未知步骤，必须按原键核对：{{ result.unknown_steps.join("、") }}
    </p>
    <p v-if="!closed && result.status !== 'delivered'">
      未报告办理成功。请到原申请查看等待原因和补正入口。
    </p>
  </section>
  <section v-if="authority" class="delivery-columns" aria-label="采购席位权威投影">
    <section aria-label="历史交付记录">
      <h3>历史交付记录</h3>
      <ul v-if="authority.historical_deliveries?.length">
        <li v-for="row in authority.historical_deliveries" :key="`${row.order_id}:${row.seat_id}:${row.source_request_id}`">
          席位 {{ row.seat_id }} · {{ row.item_id }} · 订单 {{ row.order_id }}<br />
          交付时接收人：{{ row.person_id || '不可见' }}
        </li>
      </ul>
      <p v-else>无可见且已核实的历史交付。</p>
    </section>
    <section aria-label="当前实际持有人">
      <h3>当前实际持有人</h3>
      <ul v-if="authority.current_holders?.length">
        <li v-for="row in authority.current_holders" :key="`${row.order_id}:${row.seat_id}`">
          席位 {{ row.seat_id }} · {{ row.item_id }} · 订单 {{ row.order_id }}<br />
          {{ row.status === 'verified' && row.person_id ? row.person_id : holderStatus[row.status] || '当前持有人未核实' }}
        </li>
      </ul>
      <p v-else>无可见且已核实的当前持有记录。</p>
    </section>
    <section aria-label="经授权可办剩余额度">
      <h3>经授权可办剩余额度</h3>
      <p v-if="authority.allocatable_remaining?.quantity != null">{{ authority.allocatable_remaining.quantity }} 席</p>
      <p v-else>暂不可确定</p>
      <p v-if="authority.allocatable_remaining?.reason">{{ authority.allocatable_remaining.reason }}</p>
    </section>
  </section>
</template>

<style scoped>
.delivery-columns { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr)); gap: 1rem; overflow-wrap: anywhere; }
.delivery-columns h3 { margin-block: .5rem; }
.delivery-columns ul { padding-inline-start: 1.2rem; }
.delivery-columns li + li { margin-block-start: .45rem; }
</style>
