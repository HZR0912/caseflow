import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import BusinessSummary from '../src/BusinessSummary.vue';
import ProcurementOutcome from '../src/ProcurementOutcome.vue';
import ProcurementWorkspace from '../src/ProcurementWorkspace.vue';
import RequestDetail from '../src/RequestDetail.vue';
import { ApiError } from '../src/session';
import { fmt, type Approval, type Identity, type LateReceiptRecord, type ManualClosure } from '../src/workflow';

const originalId = 'original-t17-request';
const purpose = '研发工具三席采购';
const orderId = 'original-paid-order';
const itemId = 'ci-seat';
const batchId = 'third-seat-batch';
const closedAt = '2026-11-27T12:00:00Z';
const deliveredAt = '2026-11-27T11:30:00Z';
const receivedAt = '2026-11-28T09:15:00Z';
const outcomeLabel = '[aria-label="真实采购交付"]';
const snapshotLabel = 'ul[aria-label="结案席位"]';
const lateReceiptsLabel = 'ul[aria-label="结案后补记回执"]';
const identity: Identity = {
  id: 'employee', role: 'employee', tenant: 't17-test', can_create: true,
  can_review: false, can_execute: false, can_reconcile: false, can_resolve: false,
};
const snapshotSeat = { order_id: orderId, item_id: itemId };
const snapshot: ManualClosure = {
  reason: '供应方当时无法核实第三席。', actor: 'operator', closed_at: closedAt,
  expected_seats: 3, delivered_seats: 2, unverified_seats: 1, orders: [orderId],
  seats: [
    { ...snapshotSeat, person_id: 'lin', display_name: '小林', status: 'delivered', batch_request_id: originalId },
    { ...snapshotSeat, person_id: 'zhou', display_name: '小周', status: 'delivered', batch_request_id: originalId },
    { ...snapshotSeat, person_id: 'chen', display_name: '小陈', status: 'unverified_at_closure', batch_request_id: batchId },
  ],
};
const lateReceipt: LateReceiptRecord = {
  seat_id: 'seat-3', order_id: orderId, item_id: itemId, batch_request_id: batchId,
  step_id: 'bind-chen', person_id: 'chen', display_name: '小陈',
  delivered_at: deliveredAt, received_at: receivedAt,
};
const manualClosure = {
  ...snapshot, current_delivered_seats: 3, current_unverified_seats: 0,
  late_receipts: [lateReceipt],
};
const business = {
  schema_version: 1, business_type: 'procurement', title: purpose, status: 'blocked', fields: [],
  approval: { can_decide: false }, progress: { next_action: '查看人工结案结果' },
};
const detail: Approval = {
  id: originalId, requester: identity.id, business_type: 'procurement', workflow_version: 2,
  status: 'blocked', plan_hash: 'original-plan', expires_at: '2099-01-01T00:00:00Z', expired: false,
  gates: [], current_gate: null, corrections: [], business, manually_closed: true,
  manual_closure: manualClosure,
  allocation_scope: { available: false, reason: 'reconciliation_already_closed' },
  snapshot: {
    plan: { steps: [] },
    procurement: { purpose, department_id: 'engineering', total_cents: 16500 },
  },
};
const views: VueWrapper[] = [];

function track<T extends VueWrapper>(view: T): T {
  views.push(view);
  return view;
}

afterEach(() => {
  views.splice(0).reverse().forEach(view => view.unmount());
});

it.each([
  ['ProcurementOutcome', () => mount(ProcurementOutcome, { props: { manualClosure } })],
  ['BusinessSummary', () => mount(BusinessSummary, { props: { business, manualClosure } })],
  ['RequestDetail', () => mount(RequestDetail, {
    props: {
      selected: detail, identity, busy: false,
      api: async (path: string) => {
        if (path === `/v1/workspace/requests/${originalId}/assistant-link`) return { conversation_id: null };
        throw new Error(`Unexpected GET ${path}`);
      },
    },
  })],
] as const)('%s 保留结案快照，并列展示目前已确认席位及两种回执时间', async (_name, render) => {
  const view = track(render());
  await flushPromises();
  const outcome = view.get(outcomeLabel);
  expect(outcome.text()).toContain('结案时 2/3');
  expect(outcome.text()).toContain('目前已确认 3/3');
  expect(outcome.text()).toContain('结案时未核实 1 席');

  const snapshotRows = outcome.get(snapshotLabel).findAll('li');
  expect(snapshotRows).toHaveLength(3);
  expect(snapshotRows.map(row => row.text())).toEqual([
    expect.stringContaining('小林 · 已交付'),
    expect.stringContaining('小周 · 已交付'),
    expect.stringContaining('小陈 · 结案时未核实'),
  ]);

  const receiptRows = outcome.get(lateReceiptsLabel).findAll('li');
  expect(receiptRows).toHaveLength(1);
  const receipt = receiptRows[0].text();
  for (const fact of ['小陈', `席位 ${lateReceipt.seat_id}`, `商品 ${itemId}`, `订单 ${orderId}`, `批次 ${batchId}`]) {
    expect(receipt).toContain(fact);
  }
  expect(receipt).toContain(`交付时间：${fmt(deliveredAt)}`);
  expect(receipt).toContain(`回执接收时间：${fmt(receivedAt)}`);
});

it.each([
  { personId: 'chen', recipient: 'chen', seatId: lateReceipt.seat_id, seatLabel: lateReceipt.seat_id },
  { personId: null, recipient: '已脱敏接收人', seatId: null, seatLabel: '已脱敏' },
])('交付时间缺失时保留未知状态及单独的回执接收时间（$recipient）', ({ personId, recipient, seatId, seatLabel }) => {
  const view = track(mount(ProcurementOutcome, {
    props: { manualClosure: {
      ...manualClosure,
      late_receipts: [{
        ...lateReceipt, delivered_at: null, display_name: null, person_id: personId,
        batch_request_id: null, seat_id: seatId, step_id: null,
      }],
    } },
  }));
  const receipt = view.get(`${lateReceiptsLabel} li`).text();
  expect(receipt).toContain(`${recipient} · 席位 ${seatLabel}`);
  expect(receipt).not.toContain('批次');
  expect(receipt).toContain('交付时间：未知（未以回执接收时间替代）');
  expect(receipt).not.toContain(`交付时间：${fmt(receivedAt)}`);
  expect(receipt).toContain(`回执接收时间：${fmt(receivedAt)}`);
});

function workspaceFixture({
  closed = true, canCheck = false, closure = manualClosure as ManualClosure,
  check,
}: {
  closed?: boolean;
  canCheck?: boolean;
  closure?: ManualClosure;
  check?: () => Promise<{
    manual_closure: ManualClosure;
    can_check_late_receipts: boolean;
    late_receipt_result: { recorded: number; duplicate: number };
  }>;
} = {}) {
  const activePurpose = '财务工具采购待办';
  const procurement = '/v1/procurement';
  const listingPath = `${procurement}/requests`;
  const lateReceiptsPath = `${listingPath}/${originalId}/late-receipts`;
  const detailPath = `/v1/approval-requests/${originalId}`;
  const operator = { ...identity, can_review: true, can_reconcile: true, can_resolve: true };
  let selected = {
    ...detail,
    manually_closed: closed,
    manual_closure: closed ? closure : undefined,
    can_check_late_receipts: canCheck,
    // Even stale action flags cannot reopen the original request.
    can_manual_close: true, can_decide: true, can_check_allocation: true,
    allocation_scope: { available: true, order_id: orderId, item_id: itemId },
    revision_scope: { payment_proof: 'original-payment-proof' },
    procurement_result: { delivered_seats: 2, expected_seats: 3, pending_seats: 1, orders: [orderId] },
    refundable_orders: [],
  };
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (path === lateReceiptsPath && method === 'POST' && check) {
      const { late_receipt_result, ...updated } = await check();
      selected = { ...selected, ...updated };
      return { ...selected, late_receipt_result };
    }
    if (method !== 'GET') throw new Error(`Unexpected ${method} ${path}`);
    if (path === `${procurement}/capabilities`) return operator;
    if (path === listingPath) return { items: [
      { id: originalId, status: 'blocked', summary: { purpose }, manual_closure: selected.manual_closure },
      { id: 'active-t17-request', status: 'awaiting_approval', summary: { purpose: activePurpose } },
    ] };
    if (path === `${procurement}/threshold`) return { threshold_cents: 500000, policy_version: 'test-policy' };
    if (path === `${procurement}/people`) return { department_id: 'engineering', items: [] };
    if ([`${procurement}/catalog`, `${procurement}/available-licenses`,
      `${listingPath}/${originalId}/manual-reviews`].includes(path)) return { items: [] };
    if (path.startsWith(`${detailPath}/events?`)) return { items: [], has_more: false, next_cursor: 0 };
    if (path === detailPath) return selected;
    throw new Error(`Unexpected GET ${path}`);
  });
  const view = track(mount(ProcurementWorkspace, { props: { api, identity: operator } }));
  return { view, api, activePurpose, detailPath, listingPath, lateReceiptsPath };
}

const historySelector = 'section[aria-label="已结案历史"]';
const checkLabel = '核对迟到回执';

function checkButton(view: VueWrapper) {
  return view.findAll('article button').find(button => button.text() === checkLabel);
}

it('工作台只在已结案历史列出原单，并列展示席位计数，打开后仍为只读', async () => {
  const { view, api, activePurpose, detailPath } = workspaceFixture();
  await flushPromises();

  const pending = view.findAll('h2').find(heading => heading.text() === '采购进度与待办')?.element.nextElementSibling;
  expect(pending?.tagName).toBe('UL');
  expect(pending?.textContent).toContain(activePurpose);
  expect(pending?.textContent).not.toContain(purpose);
  expect(pending?.textContent).not.toContain(originalId);

  const history = view.get('section[aria-label="已结案历史"]');
  const rows = history.get('ul').findAll('li');
  expect(rows).toHaveLength(1);
  const entry = rows[0];
  const open = entry.get('button');
  expect(open.text()).toBe(originalId);
  expect(entry.findAll('button')).toHaveLength(1);
  await open.trigger('click');
  await flushPromises();

  expect(api).toHaveBeenCalledWith(detailPath);
  const outcome = view.get(outcomeLabel);
  const selected = outcome.element.closest('article')!;
  expect(selected.textContent).toContain(`申请 ${originalId}`);
  expect(selected.querySelector('form[aria-label="人工结案"], form[aria-label="分配已付席位"]')).toBeNull();
  expect(Array.from(selected.querySelectorAll('button'), button => button.textContent?.trim()).filter(
    text => /人工结案|批准当前关口|拒绝|分配|查看核对结果/.test(text ?? ''),
  )).toEqual([]);
  expect(api.mock.calls.filter(([, init]) => (init?.method ?? 'GET') !== 'GET')).toEqual([]);
  expect(checkButton(view)).toBeUndefined();
  expect(entry.text()).toContain('结案时 2/3 · 目前已确认 3/3 席');
});

it('未结案时不展示迟到回执入口，即使详情错误地带有核对资格', async () => {
  const { view, api, detailPath } = workspaceFixture({ closed: false, canCheck: true });
  await flushPromises();
  const open = view.findAll('button').find(button => button.text().includes(purpose))!;
  await open.trigger('click');
  await flushPromises();
  expect(api).toHaveBeenCalledWith(detailPath);
  expect(view.get('article').text()).toContain(`申请 ${originalId}`);
  expect(checkButton(view)).toBeUndefined();
});

it('已结案且有资格时可核对迟到回执，无请求体提交并刷新详情和历史', async () => {
  const { view, api, listingPath, lateReceiptsPath } = workspaceFixture({
    canCheck: true, closure: snapshot,
    check: async () => ({
      manual_closure: { ...manualClosure, late_receipts: [{ ...lateReceipt, delivered_at: null }] },
      can_check_late_receipts: false,
      late_receipt_result: { recorded: 1, duplicate: 0 },
    }),
  });
  await flushPromises();
  const history = view.get(historySelector);
  expect(history.text()).toContain('已交付 2/3 席');
  await history.get('button').trigger('click');
  await flushPromises();
  const outcome = view.get(outcomeLabel);
  expect(outcome.text()).toContain('已交付 2 / 3 席 · 结案时未核实 1 席');
  expect(outcome.find(lateReceiptsLabel).exists()).toBe(false);

  const button = checkButton(view);
  expect(button?.attributes('disabled')).toBeUndefined();
  expect(button).toBeDefined();
  await button!.trigger('click');
  await flushPromises();

  expect(api.mock.calls.filter(([, init]) => (init?.method ?? 'GET') !== 'GET'))
    .toEqual([[lateReceiptsPath, { method: 'POST' }]]);
  expect(api.mock.calls.filter(([path]) => path === listingPath)).toHaveLength(2);
  expect(outcome.text()).toContain('结案时 2/3 席 · 目前已确认 3/3 席 · 结案时未核实 1 席');
  expect(history.text()).toContain('结案时 2/3 · 目前已确认 3/3 席');
  const receipt = outcome.get(`${lateReceiptsLabel} li`).text();
  expect(receipt).toContain('交付时间：未知（未以回执接收时间替代）');
  expect(receipt).toContain(`回执接收时间：${fmt(receivedAt)}`);
  expect(view.text()).toContain('已核对并补记匹配回执。');
  expect(checkButton(view)).toBeUndefined();
});

it.each([
  { duplicate: 1, closure: manualClosure, notice: '已确认此前补记结果，未重复计数。' },
  { duplicate: 0, closure: snapshot, notice: '暂未发现匹配的可补记回执，结案快照未改变。' },
])('核对不新增回执时显示反馈：$notice', async ({ duplicate, closure, notice }) => {
  const { view } = workspaceFixture({
    canCheck: true, closure,
    check: async () => ({
      manual_closure: closure, can_check_late_receipts: true,
      late_receipt_result: { recorded: 0, duplicate },
    }),
  });
  await flushPromises();
  await view.get(historySelector).get('button').trigger('click');
  await flushPromises();
  const outcome = view.get(outcomeLabel);
  const previous = outcome.text();
  await checkButton(view)!.trigger('click');
  await flushPromises();
  expect(view.get('p[role="status"].notice').text()).toBe(notice);
  expect(outcome.text()).toBe(previous);
});

it('核对冲突沿用工作台错误提示，不改写已结案详情', async () => {
  const error = new ApiError('申请状态已变化，请刷新后查看。', 409, 'reconciliation_already_closed');
  const { view, api, listingPath } = workspaceFixture({
    canCheck: true, closure: snapshot,
    check: async () => { throw error; },
  });
  await flushPromises();
  await view.get(historySelector).get('button').trigger('click');
  await flushPromises();
  const outcome = view.get(outcomeLabel);
  const previous = outcome.text();
  await checkButton(view)!.trigger('click');
  await flushPromises();
  expect(view.get('p[role="alert"].error').text()).toBe(error.message);
  expect(view.find('p[role="status"].notice').exists()).toBe(false);
  expect(outcome.text()).toBe(previous);
  expect(api.mock.calls.filter(([path]) => path === listingPath)).toHaveLength(1);
});
