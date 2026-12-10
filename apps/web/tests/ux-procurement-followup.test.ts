import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import FollowupPanel from '../src/FollowupPanel.vue';
import SeatRebindForm from '../src/SeatRebindForm.vue';
import SeatRefundForm from '../src/SeatRefundForm.vue';
import { ApiError, token } from '../src/session';

const sessionId = 'session-1';
const requestRef = { kind: 'approval', id: 'purchase-1' };
const originalHref = '#/workspace/requests/purchase-1';
const approvalQueue = '[aria-label="当前审批去向"]';
const mounted: VueWrapper[] = [];
function track<T extends VueWrapper>(w: T) { mounted.push(w); return w; }
afterEach(() => {
  while (mounted.length) mounted.pop()!.unmount();
  vi.useRealTimers();
  token.value = '';
  window.location.hash = '';
});

function feed(status = 'awaiting_approval', state = 'waiting_others', progress: Record<string, unknown> = {}, action = 'open_request') {
  return {
    events: [], cursor: 'opaque', has_more: false, fact_version: `${status}-${state}`,
    facts: {
      request_ref: requestRef, status, current_gate: 'stale-gate', progress: { state, label: '当前办理状态' },
      business: { schema_version: 1, business_type: 'procurement', title: '独立采购', status, fields: [], progress: {
        current_gate: 'procurement', waiting_reason: null, next_action: '等待合格审批人',
        candidate_ids: ['lead-account', 'backup-account'], assignment_status: 'candidates_only', ...progress,
      } },
      corrections: [], plan_version: 'original-plan', allowed_actions: [{ id: action }],
    },
    actions: [{ id: action, token: 'authorized-token' }],
  };
}
function button(w: VueWrapper, label: string) { return w.findAll('button').find(b => b.text() === label); }
function disabledBecause(w: VueWrapper, label: string, reason: string) {
  const b = button(w, label);
  expect(b?.attributes('disabled'), label).toBeDefined();
  expect(b!.element.previousElementSibling?.textContent, label).toContain(reason);
}
async function click(w: VueWrapper, label: string) {
  const b = button(w, label);
  expect(b, label).toBeDefined();
  expect(b!.attributes('disabled'), label).toBeUndefined();
  await b!.trigger('click');
  await flushPromises();
}

it('puts the authorized gate and candidate accounts before the business detail and separates aftercare from approval', async () => {
  const api = vi.fn(async (_path: string) => feed());
  const w = track(mount(FollowupPanel, { props: { api, sessionId, requestRef } }));
  await flushPromises();
  expect(w.get('h3').text()).toContain('申请单号 purchase-1');
  const queue = w.get(approvalQueue);
  expect(queue.text()).toContain('当前关口：部门主管');
  expect(queue.text()).toContain('lead-account、backup-account');
  expect(queue.text()).toContain('候选不等于已指派');
  expect(queue.text()).toContain('等待合格审批人');
  expect(queue.text()).toContain('在工作台待办审批；使用人等待交付，无须代审');
  expect(queue.element.compareDocumentPosition(w.get('[aria-label="统一业务事实"]').element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(w.text()).not.toContain('stale-gate');
  expect(w.text()).toContain('在本对话直接说“换绑”或“退席”发起售后');
  expect(w.text()).toContain('交付状态和当前权限的核验结果');
  expect(w.text()).toContain('以下入口仅用于查看原申请详情或按原键核对');
  expect(api.mock.calls.map(([path]) => path)).toEqual(['/v1/assistant/conversations/session-1/followup/approval/purchase-1']);
});

it('polls the latest gate, distinguishes pending assignment and invisible candidates, and suppresses stale candidates after approval or closure', async () => {
  vi.useFakeTimers();
  let current = feed();
  const api = vi.fn(async (_path: string) => current);
  const w = track(mount(FollowupPanel, { props: { api, sessionId, requestRef } }));
  await flushPromises();
  expect(w.get(approvalQueue).text()).toContain('lead-account');
  const poll = async () => { await vi.advanceTimersByTimeAsync(3000); await flushPromises(); };
  current = feed('pending_assignment', 'waiting_others', { current_gate: 'finance', waiting_reason: 'no_eligible_approver' });
  await poll();
  expect(w.get(approvalQueue).text()).toContain('当前关口：独立财务');
  expect(w.get(approvalQueue).text()).toContain('待指派');
  expect(w.text()).not.toContain('no_eligible_approver');
  expect(w.text()).not.toContain('lead-account');
  current = feed('awaiting_approval', 'waiting_others', { current_gate: 'finance', candidate_ids: [], assignment_status: 'unassigned' });
  await poll();
  expect(w.get(approvalQueue).text()).toContain('未取得可见的候选审批人资料');
  expect(w.get(approvalQueue).text()).not.toContain('待指派');
  current = feed('awaiting_approval', 'waiting_others', { current_gate: 'finance', candidate_ids: ['finance-account'] });
  await poll();
  expect(w.get(approvalQueue).text()).toContain('finance-account');
  expect(w.text()).not.toContain('lead-account');
  for (const [status, state] of [['approved', 'running'], ['running', 'running'], ['succeeded', 'succeeded'], ['awaiting_approval', 'manually_closed']]) {
    current = feed(status, state, { candidate_ids: ['finance-account'] });
    await poll();
    expect(w.find(approvalQueue).exists()).toBe(false);
    expect(w.text()).not.toContain('finance-account');
  }
});

it('clears the visible candidates and ignores an old polling response on identity change', async () => {
  vi.useFakeTimers();
  let late!: (value: ReturnType<typeof feed>) => void;
  const api = vi.fn(async (_path: string) => feed())
    .mockResolvedValueOnce(feed())
    .mockImplementationOnce(async () => new Promise(resolve => { late = resolve; }))
    .mockResolvedValueOnce(feed('awaiting_approval', 'waiting_others', { candidate_ids: ['new-scope-account'] }));
  const w = track(mount(FollowupPanel, { props: { api, sessionId, requestRef } }));
  await flushPromises();
  expect(w.text()).toContain('lead-account');
  await vi.advanceTimersByTimeAsync(3000);
  token.value = 'new-identity';
  late(feed('awaiting_approval', 'waiting_others', { candidate_ids: ['old-scope-late'] }));
  await flushPromises();
  expect(w.text()).not.toContain('lead-account');
  expect(w.text()).not.toContain('old-scope-late');
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(api.mock.calls[2][0]).not.toContain('cursor');
  expect(w.text()).toContain('new-scope-account');
});

it('keeps original-key navigation gated by its action token, current version and exact original href', async () => {
  const initial = feed('running', 'unknown', {}, 'reconcile');
  let response = { original_flow_required: true, fact_version: initial.fact_version, href: '#/workspace/requests/other' };
  const api = vi.fn(async (_path: string, init?: RequestInit) => init?.method === 'POST' ? response : initial);
  const w = track(mount(FollowupPanel, { props: { api, sessionId, requestRef } }));
  await flushPromises();
  await click(w, '进入原键核对');
  expect(api.mock.calls[1]).toEqual(['/v1/assistant/conversations/session-1/followup/approval/purchase-1/actions/reconcile', {
    method: 'POST', body: JSON.stringify({ token: 'authorized-token' }),
  }]);
  expect(window.location.hash).toBe('');
  response = { ...response, href: originalHref };
  await click(w, '进入原键核对');
  expect(window.location.hash).toBe(originalHref);
});

const rebindSelection = { request_id: requestRef.id, order_id: 'paid-1', seat_id: 'seat-1', receiver_person_id: 'receiver', reason: '项目交接' };
const rebindDiscovery = {
  intent: 'seat_rebind', status: 'ready', request_id: requestRef.id, sources: [{ request_id: requestRef.id }], route: 'direct',
  orders: [{ order_id: 'paid-1', item_id: 'editor', seats: [{ seat_id: 'seat-1', resource_version: 'version-1', holder_person_id: 'holder' }] }],
  receivers: [{ person_id: 'receiver', display_name: '可见接收人' }],
};
const refundOrder = { order_id: 'paid-1', item_id: 'editor', seats: [{ seat_id: 'seat-1', status: 'active', selectable: true }],
  unassigned_count: 2, refunded_count: 0, reference_unit_cap_cents: 1000 };
const refundDiscovery = { status: 'ready', request_id: requestRef.id, sources: [{ request_id: requestRef.id }], orders: [refundOrder] };
const expiry = () => new Date(Date.now() + 1000).toISOString();

it('guides rebind through the missing order, seat, receiver and reason, then refuses an expired confirmation', async () => {
  vi.useFakeTimers();
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.includes('/seat-aftercare')) return rebindDiscovery;
    if (path.endsWith('/preview')) return { route: 'direct', confirmed_digest: 'digest', confirmation: 'proof', expires_at: expiry(),
      selection: { ...rebindSelection, holder_person_id: 'holder', item_id: 'editor' } };
    throw new Error(path);
  });
  const w = track(mount(SeatRebindForm, { props: { api, sessionId, intent: 'seat_rebind' } }));
  await flushPromises();
  const selects = w.findAll('select');
  const preview = '预览改绑';
  disabledBecause(w, preview, '请选择原购订单');
  await selects[0].setValue('paid-1');
  disabledBecause(w, preview, '请选择要改绑的席位');
  await selects[1].setValue('seat-1');
  disabledBecause(w, preview, '请选择新接收人');
  await selects[2].setValue('receiver');
  disabledBecause(w, preview, '请填写改绑理由');
  await w.get('textarea').setValue('项目交接');
  await click(w, preview);
  await vi.advanceTimersByTimeAsync(1000);
  disabledBecause(w, '确认提交改绑审批', '预览已过期，请重新盘点');
  await button(w, '确认提交改绑审批')!.trigger('click');
  expect(button(w, '重新盘点')).toBeDefined();
  expect(api.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
});

it('clarifies a missing rebind source and respects an explicit asset case permission denial', async () => {
  const w = track(mount(SeatRebindForm, { props: { api: async () => ({ ...rebindDiscovery, status: 'choose_request', request_id: undefined }), sessionId, intent: 'seat_rebind' } }));
  await flushPromises();
  expect(w.text()).toContain('请先选择原采购申请');
  expect(button(w, '预览改绑')).toBeUndefined();
  await w.setProps({ caseId: 'case-1', api: async () => ({ case_id: 'case-1', status: 'pending_asset_review', can_preview: false }) });
  await flushPromises();
  expect(w.text()).toContain('当前身份无权预览');
  expect(button(w, '补盘点并预览')).toBeUndefined();
});

it('guides refund through order, seat or amount, and reason; expiry blocks confirming but allows a fresh preview', async () => {
  vi.useFakeTimers();
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.includes('/seat-aftercare')) return { ...refundDiscovery, orders: [refundOrder, { ...refundOrder, order_id: 'paid-2' }] };
    if (path.endsWith('/preview')) return { route: 'b1', cap_cents: 1000, confirmed_digest: 'digest', expires_at: expiry() };
    throw new Error(path);
  });
  const w = track(mount(SeatRefundForm, { props: { api, sessionId } }));
  await flushPromises();
  const preview = '核对退席方案';
  disabledBecause(w, preview, '请选择实付订单');
  await w.get('select').setValue('paid-1');
  disabledBecause(w, preview, '请勾选要退的具体席位，或填写要退的未分配数量');
  const units = w.get('input[type="number"]');
  await units.setValue(3);
  disabledBecause(w, preview, '未分配数量不能超过 2 席');
  await units.setValue(1);
  disabledBecause(w, preview, '请填写退席理由');
  await w.get('textarea').setValue('项目缩减');
  await click(w, preview);
  await vi.advanceTimersByTimeAsync(1000);
  disabledBecause(w, '确认提交退席申请', '预览已过期，请重新核对');
  await button(w, '确认提交退席申请')!.trigger('click');
  await click(w, preview);
  expect(api.mock.calls.filter(([, init]) => init?.method === 'POST').map(([path]) => path)).toEqual(Array(2).fill('/v1/assistant/conversations/session-1/seat-refunds/preview'));
});

it('distinguishes no eligible refund inventory from an unknown result requiring the original request', async () => {
  const api = vi.fn(async (_path: string, _init?: RequestInit) => ({ ...refundDiscovery, orders: [{ ...refundOrder, seats: [], unassigned_count: 0 }] }))
    .mockResolvedValueOnce({ ...refundDiscovery, orders: [{ ...refundOrder, seats: [], unassigned_count: 0 }] })
    .mockResolvedValueOnce({ ...refundDiscovery, outcome_unknown: true } as typeof refundDiscovery);
  const w = track(mount(SeatRefundForm, { props: { api, sessionId } }));
  await flushPromises();
  disabledBecause(w, '核对退席方案', '没有可退的具体席位，也没有已核实可退的未分配额度');
  await click(w, '刷新退席资料');
  expect(w.get('a').attributes('href')).toBe(originalHref);
  expect(button(w, '核对退席方案')).toBeUndefined();
  expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
});

it.each(['rebind', 'refund'] as const)('locks %s edits on a lost receipt and only retries the original key and payload', async (kind) => {
  vi.useFakeTimers();
  const rebind = kind === 'rebind';
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.includes('/seat-aftercare')) return rebind ? rebindDiscovery : refundDiscovery;
    if (path.endsWith('/preview')) return rebind ? { route: 'direct', confirmed_digest: 'digest', confirmation: 'proof', expires_at: expiry(),
      selection: { ...rebindSelection, holder_person_id: 'holder', item_id: 'editor' } } :
      { route: 'b1', cap_cents: 1000, confirmed_digest: 'digest', expires_at: expiry() };
    throw new ApiError('回执未取得', 503);
  });
  const w = track(rebind ? mount(SeatRebindForm, { props: { api, sessionId, intent: 'seat_rebind' } }) :
    mount(SeatRefundForm, { props: { api, sessionId } }));
  await flushPromises();
  const confirm = rebind ? '确认提交改绑审批' : '确认提交退席申请';
  if (rebind) {
    const [order, seat, receiver] = w.findAll('select');
    await order.setValue('paid-1'); await seat.setValue('seat-1'); await receiver.setValue('receiver');
  } else {
    await w.get('input[value="seat-1"]').setValue(true);
  }
  await w.get('textarea').setValue('项目交接');
  await click(w, rebind ? '预览改绑' : '核对退席方案');
  await click(w, confirm);
  await vi.advanceTimersByTimeAsync(1000);
  expect(w.get('textarea').attributes('disabled')).toBeDefined();
  expect(w.text()).toContain('上次提交结果尚未核实，请按原确认重试');
  expect(button(w, confirm)).toBeUndefined();
  await w.setProps({ disabled: true });
  disabledBecause(w, '按原确认重试', '当前页面暂不可办理');
  await w.setProps({ disabled: false });
  await click(w, '按原确认重试');
  expect(api.mock.calls.at(-2)).toEqual(api.mock.calls.at(-1));
  expect(new Headers(api.mock.calls.at(-1)![1]?.headers).get('Idempotency-Key')).toBeTruthy();
});
