import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import Form from '../src/SeatRebindForm.vue';
import Detail from '../src/RequestDetail.vue';
import Outcome from '../src/ProcurementOutcome.vue';
import { ApiError } from '../src/session';
import type { Approval } from '../src/workflow';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const sid = '92766888-dce9-4533-9e65-e7016a50d32f';
const caseId = '050e03ac-9120-4cd1-b237-d3cd7fa23941';
const root = '/v1/assistant/conversations';
const base = `${root}/${sid}`;
const casePath = `/v1/procurement/seat-rebinds/${caseId}`;
const listPath = '/v1/procurement/requests/original/seat-rebinds';
const discover = `${base}/seat-aftercare?intent=seat_rebind`;
const field = { request_id: 'original', order_id: 'paid-order', seat_id: 'seat-1', receiver_person_id: 'receiver', reason: '履行原项目' };
const selection = { ...field, holder_person_id: 'holder', item_id: 'editor-license' };
const ready = {
  intent: 'seat_rebind', status: 'ready', sources: [{ request_id: 'original' }], request_id: 'original', route: 'asset_review',
  orders: [{ order_id: field.order_id, item_id: selection.item_id, seats: [{ seat_id: field.seat_id, holder_person_id: 'holder', resource_version: 'source-version' }] }],
  receivers: [{ person_id: 'receiver', display_name: '可见的接收人' }],
};
const ack = (route: string, selected = selection) => ({ route, confirmation: 'server-confirmation', confirmed_digest: 'server-digest', expires_at: new Date(Date.now() + 60_000).toISOString(), selection: selected });
const pending = { case_id: caseId, status: 'pending_asset_review', request_ref: { kind: 'seat_rebind_case', id: caseId } };
const submitted = { case_id: caseId, status: 'submitted', request_ref: { kind: 'approval', id: 'asset-approval' } };
const identity = { tenant: 'test', id: 'employee', role: 'employee' };
const views: VueWrapper[] = [];
function track<T extends VueWrapper>(w: T) { views.push(w); return w; }
afterEach(() => { while (views.length) views.pop()!.unmount(); });
function button(view: VueWrapper, name: string) { return view.findAll('button').find((b) => b.text() === name); }
async function click(view: VueWrapper, name: string) {
  const control = button(view, name);
  expect(control, name).toBeDefined();
  expect(control!.attributes('disabled'), name).toBeUndefined();
  await control!.trigger('click');
  await flushPromises();
}
function select(view: VueWrapper, label: string) {
  return view.findAll('label').find((l) => l.text().startsWith(label))!.get('select');
}
async function fill(view: VueWrapper) {
  await select(view, '原购订单').setValue(field.order_id);
  await select(view, '席位').setValue(field.seat_id);
  await select(view, '新接收人').setValue(field.receiver_person_id);
  await view.get('textarea').setValue(` ${field.reason} `);
}

it('uses the server aftercare intent in a submitted conversation, with read-only source disambiguation', async () => {
  const detail = { id: sid, business_type: 'procurement', version: 5, expires_at: '2099-01-01T00:00:00Z',
    submissions: [{ request_ref: { kind: 'approval', id: 'original' }, business_key: 'a' }],
    current_revision: null, proposals: [], active_successor: null,
    turns: [{ turn_key: sid, version: 5, content: '用错人了，改绑', seat_aftercare: { intent: 'seat_rebind' } }] };
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === root) return { items: [] };
    if (path === base) return detail;
    if (path === discover) return { ...ready, status: 'choose_request', request_id: undefined, orders: [], sources: [...ready.sources, { request_id: 'other-original' }] };
    if (path === `${discover}&request_id=original`) return { ...ready, sources: [...ready.sources, { request_id: 'other-original' }] };
    if (path === '/v1/approval-requests/original') return { id: 'original', business_type: 'procurement' };
    if (path.includes('/followup')) throw new Error('No followup in this fixture');
    return { items: [], events: [], has_more: false };
  });
  const view = track(mount(Assistant, { props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } }));
  await flushPromises();
  const form = view.findComponent(Form);
  expect(form.exists()).toBe(true);
  expect(form.findAll('select option').map(o => o.attributes('value'))).toEqual(['', 'original', 'other-original']);
  expect(button(form, '预览改绑')).toBeUndefined();
  await select(form, '选择原申请').setValue('original');
  await flushPromises();
  expect(api.mock.calls.map(([p]) => p)).toContain(`${discover}&request_id=original`);
  expect(api.mock.calls.filter(([, init]) => init?.method)).toEqual([]);
  expect(api.mock.calls.some(([p]) => p.endsWith('/procurement-options'))).toBe(false);
});

it.each(['asset_review', 'direct'] as const)('submits exactly the frozen selection using the authorized preview route %s', async (route) => {
  const holder = route === 'asset_review' ? null : selection.holder_person_id;
  const discovered = { ...ready, orders: [{ ...ready.orders[0], seats: [{ ...ready.orders[0].seats[0], holder_person_id: holder }] }] };
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === discover) return discovered;
    if (path.endsWith('/seat-rebind/preview')) return ack(route, { ...selection, holder_person_id: holder } as typeof selection);
    if (path.endsWith('/seat-rebind')) return route === 'asset_review' ? pending : submitted;
    throw new Error(path);
  });
  const w = track(mount(Form, { props: { api, sessionId: sid, intent: 'seat_rebind' } }));
  await flushPromises();
  await fill(w);
  const locked = w.get('[aria-label="锁定席位信息"]');
  for (const fact of ['original', field.order_id, field.seat_id, selection.item_id, 'source-version', holder ?? '不可见或未核实']) {
    expect(locked.text()).toContain(fact);
  }
  expect(locked.findAll('input, select, textarea')).toHaveLength(0);
  expect(api.mock.calls.filter(([, init]) => init?.method)).toEqual([]);
  await click(w, '预览改绑');
  expect(api.mock.calls.filter(([, init]) => init?.method).map(([p, init]) => [p, JSON.parse(String(init?.body))]))
    .toEqual([[`${base}/seat-rebind/preview`, field]]);
  await click(w, route === 'asset_review' ? '确认提交资产受理' : '确认提交改绑审批');
  const [path, request] = api.mock.calls.at(-1)!;
  expect(path).toBe(`${base}/seat-rebind`);
  expect(JSON.parse(String(request?.body))).toEqual({ ...field, confirmation: 'server-confirmation' });
  expect(new Headers(request?.headers).get('Idempotency-Key')).toMatch(/^[a-f0-9-]{36}$/i);
  expect(w.get('a').attributes('href')).toBe(route === 'asset_review' ? '#/workspace/requests/original' : '#/workspace/requests/asset-approval');
  expect(w.text()).toContain(route === 'asset_review' ? '待资产受理' : '已生成改绑审批');
});

it.each([false, true])('only the authorized case assignee can preview and confirm on the case endpoint (authorized=%s)', async (authorized) => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    expect(path).toBe(casePath);
    if (!init?.method) return { ...pending, can_preview: authorized, selection };
    if (JSON.parse(String(init.body)).preview) return ack('direct');
    return submitted;
  });
  const w = track(mount(Form, { props: { api, caseId, sourceRequestId: 'original' } }));
  await flushPromises();
  expect(w.text()).toContain(`受理编号 ${caseId}`);
  expect(w.findAll('input, select, textarea')).toHaveLength(0);
  if (!authorized) {
    expect(button(w, '补盘点并预览')).toBeUndefined();
    expect(api.mock.calls).toEqual([[casePath]]);
    return;
  }
  await click(w, '补盘点并预览');
  expect(api.mock.calls[1][1]).toEqual({ method: 'POST', body: '{"preview":true}' });
  await click(w, '确认提交改绑审批');
  expect(api.mock.calls[2][1]?.body).toBe('{"confirmation":"server-confirmation"}');
  expect(new Headers(api.mock.calls[2][1]?.headers).get('Idempotency-Key')).toMatch(/^[a-f0-9-]{36}$/i);
  expect(w.get('a').attributes('href')).toBe('#/workspace/requests/asset-approval');
});

it.each(['outcome_unknown', 'inventory_unavailable', 'changed_preview'] as const)('fences confirmation when the evidence is %s', async (state) => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === discover) return state === 'outcome_unknown' ? { ...ready, status: 'blocked', route: null,
      allocation_check_url: '/v1/procurement/requests/original/allocation-check' } : ready;
    if (path.endsWith('/preview')) {
      if (state === 'inventory_unavailable') throw new ApiError('资产盘点不可达', 503);
      return ack('direct', { ...selection, seat_id: 'different-seat' });
    }
    throw new Error(`Unexpected ${init?.method} ${path}`);
  });
  const w = track(mount(Form, { props: { api, sessionId: sid, intent: 'seat_rebind' } }));
  await flushPromises();
  if (state !== 'outcome_unknown') {
    await fill(w);
    await click(w, '预览改绑');
    expect(w.get('[role="alert"]').text()).toContain('未取得可确认的盘点结果');
  } else {
    expect(w.text()).toContain('结果未知的预留');
  }
  expect(w.get('a').attributes('href')).toBe('#/workspace/requests/original');
  expect(button(w, '确认提交改绑审批')).toBeUndefined();
  expect(button(w, '确认提交资产受理')).toBeUndefined();
  expect(api.mock.calls.map(([p]) => p)).not.toContain(`${base}/seat-rebind`);
});

it('blocks a previously previewed confirmation when submit reports an unknown original effect', async () => {
  const reason = 'procurement_existing_effects_require_original_reconciliation';
  const api = vi.fn(async (path: string) => {
    if (path === discover) return ready;
    if (path.endsWith('/preview')) return ack('asset_review');
    throw new ApiError(reason, 409, reason);
  });
  const w = track(mount(Form, { props: { api, sessionId: sid, intent: 'seat_rebind' } }));
  await flushPromises();
  await fill(w);
  await click(w, '预览改绑');
  await click(w, '确认提交资产受理');
  expect(w.get('[role="alert"]').text()).toContain('结果未知的预留');
  expect(w.get('a').attributes('href')).toBe('#/workspace/requests/original');
  expect(button(w, '按原确认重试')).toBeUndefined();
  expect(button(w, '确认提交资产受理')).toBeUndefined();
});

it('ignores an authorized case read that finishes after the case and source change', async () => {
  let resolve!: (value: unknown) => void;
  const api = vi.fn(async (path: string) => path === casePath ? new Promise((done) => { resolve = done; }) :
    { case_id: 'other-case', status: 'pending_asset_review', can_preview: false });
  const w = track(mount(Form, { props: { api, caseId, sourceRequestId: 'original' } }));
  await w.setProps({ caseId: 'other-case', sourceRequestId: 'other-request' });
  await flushPromises();
  resolve({ ...pending, selection, can_preview: true });
  await flushPromises();
  expect(w.text()).not.toContain(field.order_id);
  expect(w.text()).toContain('other-case');
  expect(button(w, '补盘点并预览')).toBeUndefined();
});

it('retries ambiguous submissions using the same key and body', async () => {
  let tries = 0;
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === discover) return ready;
    if (path.endsWith('/preview')) return ack('asset_review');
    if (++tries === 1) throw new ApiError('响应丢失', 503);
    return pending;
  });
  const w = track(mount(Form, { props: { api, sessionId: sid, intent: 'seat_rebind' } }));
  await flushPromises();
  await fill(w);
  await click(w, '预览改绑');
  await click(w, '确认提交资产受理');
  expect(select(w, '席位').attributes('disabled')).toBeDefined();
  await click(w, '按原确认重试');
  expect(api.mock.calls.at(-1)).toEqual(api.mock.calls.at(-2));
});

it('recovers handled intake without linking an approval that the requester cannot read', async () => {
  let tries = 0;
  const api = vi.fn(async (path: string) => {
    if (path === discover) return ready;
    if (path.endsWith('/preview')) return ack('asset_review');
    if (++tries === 1) throw new Error('响应丢失');
    return { ...pending, status: 'submitted' };
  });
  const w = track(mount(Form, { props: { api, sessionId: sid, intent: 'seat_rebind' } }));
  await flushPromises();
  await fill(w);
  await click(w, '预览改绑');
  await click(w, '确认提交资产受理');
  await click(w, '按原确认重试');
  expect(w.text()).toContain('受理已转审批');
  expect(w.findAll('a').map(link => link.attributes('href'))).toEqual(['#/workspace/requests/original']);
});

it('uses authoritative refund inventory without showing any write control', async () => {
  const api = vi.fn(async (_path: string, _init?: RequestInit) => ({ ...ready, intent: 'seat_refund', status: 'blocked', route: null }));
  const w = track(mount(Form, { props: { api, sessionId: sid, intent: 'seat_refund' } }));
  await flushPromises();
  expect(w.get('[aria-label="可见席位盘点"]').text()).toContain(field.seat_id);
  expect(w.text()).toContain('按席退款暂不在此提交');
  expect(button(w, '预览改绑')).toBeUndefined();
  expect(api.mock.calls).toEqual([[`${base}/seat-aftercare?intent=seat_refund`]]);
});

const outcome = {
  status: 'delivered', historical_deliveries: [{ seat_id: 'seat-1', order_id: 'paid-order', item_id: 'editor', person_id: 'original-person', source_request_id: 'original' }],
  current_holders: [{ seat_id: 'seat-1', order_id: 'paid-order', item_id: 'editor', person_id: 'actual-person', status: 'verified' },
    { seat_id: 'seat-2', order_id: 'paid-order', item_id: 'editor', person_id: 'not-authorized', status: 'not_visible' }],
  allocatable_remaining: { quantity: null, reason: '无资格查看可办额度' },
};
const approval: Approval = { id: 'original', business_type: 'procurement', requester: identity.id, status: 'succeeded',
  plan_hash: 'original-plan', expires_at: '2099-01-01T00:00:00Z', expired: false, corrections: [], can_return_correction: false,
  business: { title: '编辑器采购', status: 'succeeded', fields: [], progress: {}, approval: { can_decide: false }, delivery: outcome },
  snapshot: { procurement: { purpose: '编辑器采购' }, plan: { steps: [] } } };

it('keeps three facts separate and renders authorized source case progress in request detail', async () => {
  const api = vi.fn(async (p: string) => {
    if (p === listPath) return { items: [pending] };
    if (p === casePath) return { ...pending, selection, can_preview: false };
    return {};
  });
  const w = track(mount(Detail, { props: { selected: approval, identity, busy: false, api } }));
  await flushPromises();
  const cols = w.get('[aria-label="采购席位权威投影"]');
  expect(cols.get('[aria-label="历史交付记录"]').text()).toContain('original-person');
  expect(cols.get('[aria-label="历史交付记录"]').text()).not.toContain('actual-person');
  expect(cols.get('[aria-label="当前实际持有人"]').text()).toContain('actual-person');
  expect(cols.get('[aria-label="当前实际持有人"]').text()).not.toContain('not-authorized');
  expect(cols.get('[aria-label="经授权可办剩余额度"]').text()).toContain('无资格查看可办额度');
  expect(cols.get('[aria-label="经授权可办剩余额度"]').text()).not.toContain('0 席');
  await click(w, `查看受理单 ${caseId}`);
  expect(w.findComponent(Form).exists()).toBe(true);
  expect(button(w, '补盘点并预览')).toBeUndefined();
  expect(api.mock.calls.map(([p]) => p)).toContain(casePath);
});

it('distinguishes an authorized zero from an unknown remaining entitlement', () => {
  const w = track(mount(Outcome, { props: { result: { ...outcome, allocatable_remaining: { quantity: 0, reason: null } } } }));
  expect(w.get('[aria-label="经授权可办剩余额度"]').text()).toContain('0 席');
});
