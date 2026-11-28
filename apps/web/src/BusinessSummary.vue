<script setup lang="ts">
import { computed } from 'vue';
import DataState from './DataState.vue';
import ProcurementOutcome from './ProcurementOutcome.vue';
import BusinessStatus from './BusinessStatus.vue';
import { money } from './money';
import type { ManualClosure } from './workflow';
const props = defineProps<{ business: any; manualClosure?: ManualClosure }>();
// Some read projections carry the next action but not the root closure snapshot.
const closed = computed(() => Boolean(props.manualClosure) ||
  props.business.progress?.next_action === '查看人工结案结果');
</script>
<template>
  <section class="business-summary" aria-label="统一业务事实">
    <h3>{{ business.title }}</h3>
    <BusinessStatus v-if="!closed" :status="business.status" />
    <dl class="review-values">
      <div v-for="field in business.fields" :key="field.label"><dt>{{ field.label }}</dt><dd><template v-if="field.state === 'known'">{{ field.value }}</template><DataState v-else :state="field.state" /></dd></div>
    </dl>
    <section v-if="business.financials" aria-label="审批与付款口径">
      <h3>审批与付款口径</h3>
      <dl class="review-values">
        <div><dt>整单审批口径</dt><dd>{{ money(business.financials.approval_cents) }}</dd></div>
        <div><dt>原已付金额</dt><dd>{{ money(business.financials.original_paid_cents) }}</dd></div>
        <div><dt>本版本应付金额</dt><dd>{{ money(business.financials.version_payable_cents) }}</dd></div>
        <div v-if="business.financials.refund_cents != null"><dt>本次申请退款</dt><dd>{{ money(business.financials.refund_cents) }}</dd></div>
      </dl>
      <p>应付为批准范围；实际付款、退款与交付分别以原收据核验。</p>
    </section>
    <ProcurementOutcome :result="business.delivery" :manual-closure="manualClosure" :closed="closed" />
    <section v-if="business.payments" aria-label="实际付款事实">
      <h3>实际付款事实</h3>
      <p>原收据确认付款 {{ money(business.payments.confirmed_paid_cents) }}；已退款 {{ money(business.payments.confirmed_refunded_cents) }}。</p>
      <p v-if="business.payments.has_unknown" role="status">仍有结果未知步骤，以上仅为已确认金额；继续按原键核对。</p>
      <p>原订单、付款、交付与失败记录在取消、过期或人工结案后继续保留。</p>
    </section>
  </section>
</template>
