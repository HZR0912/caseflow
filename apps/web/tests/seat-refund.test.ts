import { flushPromises, mount, type DOMWrapper, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Refund from '../src/SeatRefundForm.vue';
import Assistant from '../src/AssistantConversation.vue';
import Detail from '../src/RequestDetail.vue';
import Workspace from '../src/ProcurementWorkspace.vue';
import type { Approval } from '../src/workflow';
import { ApiError } from '../src/session';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const sid = '92766888-dce9-4533-9e65-e7016a50d32f';
const base = `/v1/assistant/conversations/${sid}`;
const discover = `${base}/seat-aftercare?intent=seat_refund`;
const refunds = `${base}/seat-refunds`;
const list = '/v1/procurement/requests/original/seat-refunds';
const resolve = '/v1/procurement/manual-reviews/review-1/resolve';
const holderVersion = 'a'.repeat(64);
const stop = '/v1/assistant/seat-refund-cases/case-1/stops/active-seat';
const order = { order_id: 'order-1', item_id: 'editor', unassigned_count: 2, refunded_count: 1, reference_unit_cap_cents: 5500,
  seats: [{ seat_id: 'active-seat', status: 'active', selectable: true, holder_person_id: 'visible-holder' },
    { seat_id: 'inactive-seat', status: 'inactive', selectable: true },
    { seat_id: 'refunded-seat', status: 'refunded', selectable: false }] };
const ready = { intent: 'seat_refund', status: 'ready', request_id: 'original', sources: [{ request_id: 'original' }], orders: [order], cases: [] };
const proof = (route = 'b2') => ({ route, cap_cents: 9800, confirmed_digest: 'sealed-selection', expires_at: new Date(Date.now() + 60_000).toISOString() });
const projected = { case_id: 'case-1', order_id: 'order-1', seat_units: 2, status: 'pending_stop' };
const review = { review_id: 'review-1', case_id: 'case-1', status: 'manual_review_required', cap_cents: 9800, version: 2, can_resolve: true };
const views: VueWrapper[] = [];
const track = <T extends VueWrapper>(view: T) => { views.push(view); return view; };
afterEach(() => { while (views.length) views.pop()!.unmount(); });
type RefundView = VueWrapper | DOMWrapper<Element>;
const btn = (w: RefundView, text: string) => w.findAll('button').find((b) => b.text() === text);
async function click(w: RefundView, text: string) {
  const button = btn(w, text);
  expect(button, text).toBeDefined();
  expect(button!.attributes('disabled'), text).toBeUndefined();
  await button!.trigger('click');
  await flushPromises();
}
const writes = (calls: [string, RequestInit?][]) => calls.filter(([, init]) => init?.method === 'POST');
const key = (init?: RequestInit) => new Headers(init?.headers).get('Idempotency-Key');
async function employee(api: (path: string, init?: RequestInit) => Promise<any>) {
  const w = track(mount(Refund, { props: { api, sessionId: sid } }));
  await flushPromises();
  return w;
}
async function finance(api: (path: string, init?: RequestInit) => Promise<any>) {
  const w = track(mount(Refund, { props: { api, requestId: 'original' } }));
  await flushPromises();
  return w;
}
async function choose(w: RefundView, seat?: string, count = '1') {
  if (seat) await w.get(`input[value="${seat}"]`).setValue(true);
  await w.get('input[type="number"]').setValue(count);
  await w.get('textarea').setValue('  项目缩减  ');
}
async function decide(w: VueWrapper, decision: 'approve' | 'reject') {
  await click(w, '在线核定 review-1');
  const form = w.get('form');
  await form.get(`input[value="${decision}"]`).setValue(true);
  if (decision === 'approve') await form.get('input[type="number"]').setValue('4800');
  else expect(form.find('input[type="number"]').exists()).toBe(false);
  await form.get('textarea').setValue(' 财务已核对凭证 ');
  return form;
}

it('mounts the dedicated refund form on a submitted conversation and disambiguates without writes', async () => {
  const root = '/v1/assistant/conversations';
  const o2 = { ...order, order_id: 'other-paid-order' };
  const sources = [{ request_id: 'original' }, { request_id: 'other' }];
  const detail = { id: sid, business_type: 'procurement', version: 5, expires_at: '2099-01-01T00:00:00Z',
    submissions: [{ request_ref: { kind: 'approval', id: 'original' }, business_key: 'a' }], current_revision: null, proposals: [], active_successor: null,
    turns: [{ turn_key: sid, version: 5, content: '退一席', seat_aftercare: { intent: 'seat_refund' } }] };
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === base) return detail;
    if (path === discover) return { ...ready, status: 'choose_request', sources, request_id: undefined, orders: [] };
    if (path === `${discover}&request_id=original`) return { ...ready, sources, orders: [order, o2] };
    if (path.includes('/followup')) throw new Error('No followup in fixture');
    if (path === root) return { items: [] };
    if (path === '/v1/approval-requests/original') return { id: 'original', business_type: 'procurement' };
    return { items: [], events: [], has_more: false };
  });
  const w = track(mount(Assistant, { props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } }));
  await flushPromises();
  const form = w.getComponent(Refund);
  await form.get('select').setValue('original');
  await flushPromises();
  const dropdown = form.findAll('select')[1];
  expect(dropdown.findAll('option').map((o) => o.attributes('value'))).toEqual(['', 'order-1', 'other-paid-order']);
  expect(form.find('fieldset').exists()).toBe(false);
  await dropdown.setValue('other-paid-order');
  expect(form.text()).toContain('具体席位');
  expect(writes(api.mock.calls)).toEqual([]);
  expect(api.mock.calls.some(([p]) => p.endsWith('/procurement-options'))).toBe(false);
});

it('previews in the conversation modal, then confirms from the right-hand refund details', async () => {
  const detail = { id: sid, business_type: 'procurement', version: 5, expires_at: '2099-01-01T00:00:00Z',
    submissions: [{ request_ref: { kind: 'approval', id: 'original' }, business_key: 'a' }], current_revision: null, proposals: [], active_successor: null,
    turns: [{ turn_key: sid, version: 5, content: '退一席', seat_aftercare: { intent: 'seat_refund' } }] };
  const selection = { request_id: 'original', order_id: 'order-1', seat_ids: ['active-seat'], unassigned_count: 1, reason: '项目缩减' };
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === base) return detail;
    if (path.startsWith(discover)) return ready;
    if (path === `${refunds}/preview`) return proof();
    if (path === refunds) return { ...projected, request_id: 'original' };
    if (path.includes('/followup')) throw new Error('No followup in fixture');
    if (init?.method === 'POST') throw new Error(path);
    return { items: [], events: [], has_more: false };
  });
  const w = track(mount(Assistant, { props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } }));
  await flushPromises();
  const dialog = w.get('[role="dialog"][aria-label="按席申请退款"]');
  await choose(dialog, 'active-seat');
  expect(btn(w, '确认提交退席申请')).toBeUndefined();
  await click(dialog, '核对退席方案');
  expect(w.find('[role="dialog"][aria-label="按席申请退款"]').exists()).toBe(false);
  expect(writes(api.mock.calls)).toEqual([[`${refunds}/preview`, { method: 'POST', body: JSON.stringify(selection) }]]);
  const pane = w.get('aside.assistant-pane');
  expect(pane.get('h2').text()).toBe('退款申请详情');
  const preview = pane.get('[aria-label="退席冻结预览"]');
  expect(preview.text()).toContain('active-seat');
  expect(preview.text()).toContain('项目缩减');
  expect(preview.text()).toContain('不是已批准金额');
  await click(pane, '确认提交退席申请');
  expect(writes(api.mock.calls)).toHaveLength(2);
  const [path, init] = writes(api.mock.calls)[1];
  expect(path).toBe(refunds);
  expect(JSON.parse(init!.body as string)).toEqual({ ...selection, confirmed_digest: 'sealed-selection' });
  expect(key(init)).toMatch(/^[a-f0-9-]{36}$/i);
  expect(pane.get('[aria-label="退席案件进度"]').text()).toContain('待停用');
});

it.each(['b1', 'b2'])('freezes the exact %s selection then confirms with a UUID, without amounts', async (route) => {
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.startsWith(discover)) return ready;
    if (path === `${refunds}/preview`) return proof(route);
    if (path === refunds) return { ...projected, status: route === 'b1' ? 'awaiting_approval' : 'pending_stop' };
    throw new Error(path);
  });
  const w = await employee(api);
  expect(w.text()).toContain('单席参考上限');
  expect(w.text()).toContain('已停用');
  expect(w.get('input[value="refunded-seat"]').attributes('disabled')).toBeDefined();
  await choose(w, route === 'b2' ? 'active-seat' : undefined);
  const selection = { request_id: 'original', order_id: 'order-1', seat_ids: route === 'b2' ? ['active-seat'] : [], unassigned_count: 1, reason: '项目缩减' };
  await click(w, '核对退席方案');
  expect(w.get('[aria-label="退席冻结预览"]').text()).toContain('不是已批准金额');
  expect(w.text()).toContain(route === 'b1' ? '独立财务审批' : '独立财务核定最终金额');
  expect(writes(api.mock.calls)).toEqual([[`${refunds}/preview`, { method: 'POST', body: JSON.stringify(selection) }]]);
  await click(w, '确认提交退席申请');
  const post = writes(api.mock.calls)[1];
  expect(post[0]).toBe(refunds);
  expect(JSON.parse(post[1]!.body as string)).toEqual({ ...selection, confirmed_digest: 'sealed-selection' });
  expect(key(post[1])).toMatch(/^[a-f0-9-]{36}$/i);
  expect(w.text()).not.toContain('已回账');
});

it('clears a stale confirmation and rereads discovery before another preview', async () => {
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.startsWith(discover)) return ready;
    if (path.endsWith('/preview')) return proof();
    throw new ApiError('changed', 409, 'confirmed_plan_changed_or_expired');
  });
  const w = await employee(api);
  await choose(w, 'inactive-seat');
  await click(w, '核对退席方案');
  await click(w, '确认提交退席申请');
  expect(api.mock.calls.at(-1)).toEqual([`${discover}&request_id=original`]);
  expect(w.get('[role="alert"]').text()).toContain('重新确认');
  expect(btn(w, '确认提交退席申请')).toBeUndefined();
  expect(btn(w, '核对退席方案')!.attributes('disabled')).toBeDefined();
});

it('blocks unknown discovery and points to the original page, never POSTing allocation check itself', async () => {
  const api = vi.fn(async (_path: string, _init?: RequestInit) => ({ ...ready, outcome_unknown: true, allocation_check_url: '/v1/procurement/requests/original/allocation-check' }));
  const w = await employee(api);
  expect(w.get('a').attributes('href')).toBe('#/workspace/requests/original');
  expect(btn(w, '确认提交退席申请')).toBeUndefined();
  expect(btn(w, '核对退席方案')).toBeUndefined();
  expect(writes(api.mock.calls)).toEqual([]);
});

it('keeps the same key and bytes for a lost submit response', async () => {
  let sends = 0;
  const api = vi.fn(async (p: string, _init?: RequestInit) => {
    if (p.startsWith(discover)) return ready;
    if (p.endsWith('/preview')) return proof();
    if (!sends++) throw new Error('lost response');
    return projected;
  });
  const w = await employee(api);
  await choose(w, 'inactive-seat');
  await click(w, '核对退席方案');
  await click(w, '确认提交退席申请');
  await click(w, '按原确认重试');
  expect(writes(api.mock.calls)[2]).toEqual(writes(api.mock.calls)[1]);
});

it.each(['approve', 'reject'] as const)('rereads authority then submits strict finance decision %s', async (decision) => {
  let settled = false;
  const api = vi.fn(async (p: string, _init?: RequestInit) => {
    if (p === list) return { cases: [], reviews: settled ? [] : [review] };
    expect(p).toBe(resolve);
    settled = true;
    return { review_id: 'review-1', status: decision === 'approve' ? 'approved' : 'rejected', version: 3, approved_cents: 4800 };
  });
  const w = await finance(api);
  const form = await decide(w, decision);
  if (decision === 'approve') {
    await form.get('input[type="number"]').setValue('9801');
    expect(btn(w, '确认财务裁决')!.attributes('disabled')).toBeDefined();
    expect(form.text()).toContain('核定金额不得超过');
    await form.trigger('submit');
    await flushPromises();
    expect(api.mock.calls.map(([p]) => p)).toEqual([list]);
    await form.get('input[type="number"]').setValue('4800.5');
    expect(btn(w, '确认财务裁决')!.attributes('disabled')).toBeDefined();
    await form.get('input[type="number"]').setValue('4800');
  }
  await form.trigger('submit');
  await flushPromises();
  expect(api.mock.calls.map(([p]) => p)).toEqual([list, list, resolve, list]);
  const request = api.mock.calls[2][1]!;
  expect(JSON.parse(request.body as string)).toEqual({ expected_version: 2, decision, reason: '财务已核对凭证', ...(decision === 'approve' ? { amount_cents: 4800 } : {}) });
  expect(key(request)).toMatch(/^[a-f0-9-]{36}$/i);
  expect(w.text()).toContain(decision === 'approve' ? '尚未确认回账' : '本次未退款');
});

it.each(['authority', 'version'] as const)('blocks POST when the reread changes %s', async (field) => {
  let reads = 0;
  const api = vi.fn(async (_p: string, _init?: RequestInit) => ({ reviews: [reads++ ? { ...review, ...(field === 'authority' ? { can_resolve: false } : { version: 3 }) } : review], cases: [] }));
  const w = await finance(api);
  await (await decide(w, 'approve')).trigger('submit');
  await flushPromises();
  expect(writes(api.mock.calls)).toEqual([]);
  expect(w.get('[role="alert"]').text()).toContain('裁决资格、金额上限或版本已变化');
  if (field === 'authority') expect(btn(w, '在线核定 review-1')).toBeUndefined();
  expect(w.find('form').exists()).toBe(false);
});

it('requires explicit authority, not an owner or visible record, and distinguishes settlement states', async () => {
  const rows = [['pending_stop', null], ['manual_review_required', null], ['rejected', null], ['awaiting_approval', null], ['awaiting_approval', 'outcome_unknown'], ['refunded', 'refunded']];
  const api = vi.fn(async (_p: string) => ({ reviews: [{ ...review, can_resolve: false, owner_id: 'finance' }], cases: rows.map(([status, refund_status], i) => ({ ...projected, case_id: `case-${i}`, status, refund_status })) }));
  const w = await finance(api);
  const progress = w.get('[aria-label="退席案件进度"]').findAll('li');
  expect(progress.map((row) => row.text())).toEqual(['待停用', '待财务核定', '已拒绝', '待审批或回账', '供应方结果未知，须按原操作核对', '退款收据已确认，已回账'].map((label) => `order-1 · 2 席 · ${label}`));
  expect(btn(w, '在线核定 review-1')).toBeUndefined();
});

it.each([
  ['refunded', 'refunded', '退款收据已确认，已回账'],
  ['refunded', null, '退款收据待核实'],
  ['awaiting_approval', 'succeeded', '退款执行已完成，回账待核实'],
  ['awaiting_approval', 'awaiting_approval', '退款待审批'],
  ['awaiting_approval', 'rejected', '退款审批未通过'],
  ['awaiting_approval', 'failed', '退款执行失败'],
  ['awaiting_approval', 'outcome_unknown', '供应方结果未知，须按原操作核对'],
])('keeps the approved review historical when its case is %s and execution is %s', async (status, refund_status, expected) => {
  const api = vi.fn(async (_p: string, _init?: RequestInit) => ({
    cases: [{ ...projected, review_id: review.review_id, refund_request_id: 'refund-1', status, refund_status }],
    reviews: [{ ...review, status: 'approved', approved_cents: 8300, execution_request_id: 'refund-1', can_resolve: false, refund_status }],
  }));
  const w = await finance(api);
  const progress = w.get('[aria-label="退席案件进度"]');
  const history = w.get('[aria-label="财务核定记录"]');
  expect(progress.text()).toContain(expected);
  expect(history.text()).toContain('财务已批准');
  expect(history.text()).toContain('¥83.00');
  expect(history.text()).not.toContain(expected);
  expect(w.text()).not.toContain('待审批或回账');
  if (refund_status !== 'refunded') expect(w.text()).not.toContain('已回账');
  expect(btn(w, '在线核定 review-1')).toBeUndefined();
  expect(writes(api.mock.calls)).toEqual([]);
});

it('reads the authorized exact stop and requires explicit confirmation before creating an independent approval', async () => {
  const api = vi.fn(async (p: string, init?: RequestInit) => {
    if (p === list) return { reviews: [], cases: [{ ...projected, stops: [{ seat_id: 'active-seat', status: 'pending_asset_review', can_handle_stop: true, handle_url: stop }, { seat_id: 'foreign-seat', status: 'pending_asset_review', can_handle_stop: false, handle_url: stop }] }] };
    expect(p).toBe(stop);
    if (init?.method) return { seat_id: 'active-seat', request_id: 'stop-approval', status: 'pending' };
    return { seat_id: 'active-seat', status: 'pending_asset_review', holder_person_id: 'holder', resource_version: holderVersion };
  });
  const w = await finance(api);
  expect(btn(w, '核对停用席位 foreign-seat')).toBeUndefined();
  await click(w, '核对停用席位 active-seat');
  expect(w.get('[aria-label="待确认停用席位"]').text()).toContain('holder');
  expect(writes(api.mock.calls)).toEqual([]);
  await click(w, '确认提交独立停用审批');
  expect(writes(api.mock.calls)).toEqual([[stop, { method: 'POST', body: JSON.stringify({ resource_version: holderVersion }) }]]);
  expect(w.text()).toContain('尚未确认停用，未退款');
});

it.each(['authority', 'handle URL', 'unknown outcome', 'linked child'] as const)('hides the stop action when the projection has %s', async (blockedBy) => {
  const stopRow = { seat_id: 'active-seat', status: 'pending_asset_review', can_handle_stop: true, handle_url: stop };
  const stopOverrides = {
    authority: { can_handle_stop: false },
    'handle URL': { handle_url: `${stop}-other` },
    'unknown outcome': {},
    'linked child': { request_id: 'existing-stop-approval' },
  };
  const api = vi.fn(async (_p: string, _init?: RequestInit) => ({
    reviews: [], cases: [{ ...projected, stops: [
      { ...stopRow, ...stopOverrides[blockedBy] },
      ...(blockedBy === 'unknown outcome' ? [{ seat_id: 'other-seat', status: 'outcome_unknown' }] : []),
    ] }],
  }));
  const w = await finance(api);
  expect(btn(w, '核对停用席位 active-seat')).toBeUndefined();
  expect(btn(w, '确认提交独立停用审批')).toBeUndefined();
  expect(api.mock.calls).toEqual([[list]]);
});

it('hides the review action when the linked case has an unknown outcome', async () => {
  const api = vi.fn(async (_p: string, _init?: RequestInit) => ({
    reviews: [review], cases: [{ ...projected, refund_status: 'outcome_unknown' }],
  }));
  const w = await finance(api);
  expect(w.text()).toContain('结果未知');
  expect(btn(w, '在线核定 review-1')).toBeUndefined();
  expect(api.mock.calls).toEqual([[list]]);
});

it('clears holder and review controls on account change and ignores a late authorized projection', async () => {
  let completeOldRead!: (value: object) => void;
  const stale = { reviews: [review], cases: [{ ...projected, stops: [
    { seat_id: 'active-seat', status: 'pending_asset_review', can_handle_stop: true, handle_url: stop },
  ] }] };
  let reads = 0;
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === stop) return { seat_id: 'active-seat', status: 'pending_asset_review', holder_person_id: 'old-holder', resource_version: holderVersion };
    if (++reads === 1) return stale;
    if (reads === 2) return new Promise<object>((resolve) => { completeOldRead = resolve; });
    return { reviews: [{ ...review, can_resolve: false }], cases: [{ ...projected, stops: [
      { seat_id: 'active-seat', status: 'pending_asset_review', can_handle_stop: false },
    ] }] };
  });
  const w = track(mount(Refund, { props: { api, requestId: 'original', identityKey: 'finance-old' } }));
  await flushPromises();
  await click(w, '核对停用席位 active-seat');
  expect(w.text()).toContain('old-holder');
  await (await decide(w, 'approve')).trigger('submit');
  await flushPromises();
  expect(w.text()).toContain('old-holder');
  expect(w.find('[aria-label="独立财务裁决"]').exists()).toBe(true);
  await w.setProps({ identityKey: 'finance-new' });
  await flushPromises();
  completeOldRead(stale);
  await flushPromises();
  expect(w.text()).not.toContain('old-holder');
  expect(w.find('[aria-label="独立财务裁决"]').exists()).toBe(false);
  expect(btn(w, '在线核定 review-1')).toBeUndefined();
  expect(btn(w, '核对停用席位 active-seat')).toBeUndefined();
  expect(btn(w, '确认提交独立停用审批')).toBeUndefined();
  expect(writes(api.mock.calls)).toEqual([]);
  expect(w.emitted('finance-action-completed')).toBeUndefined();
});

const viewer = { id: 'finance', tenant: 'test', role: 'finance' };
const original = { id: 'original', status: 'succeeded', business_type: 'procurement', requester: 'employee', summary: { purpose: '原付订单' },
  plan_hash: 'hash', expires_at: '2099-01-01T00:00:00Z', expired: false, can_return_correction: false,
  business: { title: '原付订单', status: 'succeeded', fields: [], progress: {}, approval: { can_decide: false },
    delivery: { historical_deliveries: [], current_holders: [], allocatable_remaining: { quantity: 2, reason: null } } },
  snapshot: { procurement: { purpose: '原付订单' }, plan: { steps: [] } }, corrections: [] } satisfies Approval;

it('links employee reconciliation to an authorized explicit check on the original detail', async () => {
  const check = '/v1/procurement/requests/original/allocation-check';
  const api = vi.fn(async (url: string, _init?: RequestInit) => {
    if (url === check) return { verification: { outcome: 'verified_not_committed' } };
    if (url === list) return { reviews: [review], cases: [] };
    return { items: [] };
  });
  const selected = { ...original, can_check_allocation: true };
  const w = track(mount(Detail, { props: { selected, identity: viewer, busy: false, api } }));
  await flushPromises();
  expect(w.getComponent(Refund).props('requestId')).toBe('original');
  expect(writes(api.mock.calls)).toEqual([]);
  await click(w, '核对原分配结果');
  expect(writes(api.mock.calls)).toEqual([[check, { method: 'POST' }]]);
  expect(w.emitted('refresh')).toHaveLength(1);
  expect(w.text()).toContain('已核实原分配未成功');
  await w.setProps({ selected: { ...original } });
  expect(btn(w, '核对原分配结果')).toBeUndefined();
});

it('opens the source-scoped finance panel in the procurement workspace without changing legacy reads', async () => {
  const api = vi.fn(async (url: string, _init?: RequestInit) => {
    if (url === '/v1/procurement/capabilities') return {};
    if (url === '/v1/procurement/requests') return { items: [original] };
    if (url === '/v1/approval-requests/original') return original;
    if (url === list) return { reviews: [review], cases: [] };
    return { items: [] };
  });
  const w = track(mount(Workspace, { props: { identity: viewer, api } }));
  await flushPromises();
  const request = w.findAll('button').find((b) => b.text().startsWith('原付订单'));
  expect(request).toBeDefined();
  await request!.trigger('click');
  await flushPromises();
  expect(w.getComponent(Refund).props('requestId')).toBe('original');
  expect(btn(w, '在线核定 review-1')).toBeDefined();
  expect(api.mock.calls.map(([url]) => url)).toEqual(expect.arrayContaining([list, '/v1/procurement/requests/original/manual-reviews']));
  expect(writes(api.mock.calls)).toEqual([]);
});
