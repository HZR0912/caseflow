import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import App from '../src/App.vue';
import AssistantConversation from '../src/AssistantConversation.vue';
import BusinessSummary from '../src/BusinessSummary.vue';
import FollowupPanel from '../src/FollowupPanel.vue';
import ProcurementOutcome from '../src/ProcurementOutcome.vue';
import ProcurementWorkspace from '../src/ProcurementWorkspace.vue';
import RequestDetail from '../src/RequestDetail.vue';
import { capabilities, token } from '../src/session';
import type { Identity } from '../src/workflow';

const originalId = 'original-t16-request';
const activeId = 'active-t16-request';
const thirdId = 'allocation-batch';
const purpose = '研发工具三席采购';
const activePurpose = '财务工具三席采购';
const thirdPurpose = '第三席分配批次';
const orderId = 'original-paid-order';
const itemId = 'ci-seat';
const reason = '供应方无法核实第三席，保留两席交付记录。';
const now = '2026-11-27T12:00:00Z';
const expires = '2099-01-01T00:00:00Z';
const procurement = '/v1/procurement';
const approvals = '/v1/approval-requests';
const detailPath = (id: string) => `${approvals}/${id}`;
const closePath = `${procurement}/requests/${originalId}/manual-close`;
const outcome = '[aria-label="真实采购交付"]';
const applicant: Identity = {
  tenant: 'test', id: 'employee', role: 'employee', can_create: true,
  can_review: false, can_execute: false, can_reconcile: false, can_resolve: false,
};
const operator: Identity = {
  ...applicant, id: 'security', role: 'security_admin', can_create: false,
  can_review: true, can_reconcile: true, can_resolve: true,
};
const seats = [
  { person_id: 'lin', display_name: '小林', status: 'delivered', batch_request_id: originalId },
  { person_id: 'zhou', display_name: '小周', status: 'delivered', batch_request_id: originalId },
  { person_id: 'chen', display_name: '小陈', status: 'unverified_at_closure', batch_request_id: thirdId },
].map(seat => ({ ...seat, order_id: orderId, item_id: itemId }));
const manualClosure = {
  reason, actor: operator.id, closed_at: now, expected_seats: 3, delivered_seats: 2,
  unverified_seats: 1, orders: [orderId], seats,
};
const cleanup: (() => void)[] = [];
const initialUrl = location.href;

afterEach(() => {
  cleanup.splice(0).reverse().forEach(unmount => unmount());
  vi.unstubAllGlobals();
  token.value = '';
  capabilities.value = {};
  history.replaceState(null, '', initialUrl);
  localStorage.removeItem(`caseflow:view:v1:${applicant.tenant}:${applicant.id}`);
  for (const identity of [applicant, operator]) {
    sessionStorage.removeItem(`caseflow:p7:attempt:${identity.tenant}:${identity.id}`);
  }
});

function track<T extends VueWrapper>(view: T): T {
  cleanup.push(() => view.unmount());
  return view;
}

function request(id: string, closed: boolean, identity: Identity, pendingVerification = true) {
  const title = id === originalId ? purpose : activePurpose;
  const { status: _, ...pendingSeat } = seats[2];
  const delivery = {
    status: pendingVerification ? 'needs_reconciliation' : 'partially_delivered', expected_seats: 3, delivered_seats: 2,
    pending_seats: pendingVerification ? 0 : 1, pending_verification_seats: pendingVerification ? 1 : 0,
    orders: [orderId],
    deliveries: seats.slice(0, 2).map(({ person_id }) => ({
      person_id, seat_id: `seat-${person_id}`, receipt_key: `receipt-${person_id}`,
    })),
    pending_verification: pendingVerification ? [{ ...pendingSeat, step_id: 'bind-chen' }] : [],
  };
  return {
    id, requester: applicant.id, business_type: 'procurement', workflow_version: 2,
    // Closure preserves the original execution history and does not change this status.
    status: 'blocked', plan_hash: 'original-plan', expires_at: expires, expired: false,
    created_at: now, gates: [], current_gate: null, corrections: [],
    summary: { purpose: title, currency: 'CNY', total_cents: 16500 },
    snapshot: {
      plan: { steps: [] },
      procurement: { purpose: title, department_id: 'engineering', total_cents: 16500,
        quotes: [{ item_id: itemId, quantity: 3, total_cents: 16500, valid_until: expires }] },
    },
    can_manual_close: !closed && identity.can_resolve,
    can_check_allocation: !closed && identity.can_reconcile,
    can_revise: false, can_return_correction: false, can_decide: false,
    allocation_scope: { available: false, reason: closed
      ? 'reconciliation_already_closed' : 'procurement_existing_effects_require_original_reconciliation' },
    revision_scope: closed
      ? { available: false, reason: 'reconciliation_already_closed' }
      : { available: false, paid_cents: 16500 },
    refundable_orders: pendingVerification ? [] : [orderId], procurement_result: delivery,
    business: {
      schema_version: 1, business_type: 'procurement', title, status: 'blocked', fields: [],
      approval: { can_decide: false }, delivery,
      progress: { next_action: closed ? '查看人工结案结果' : '核对原收据及剩余范围' },
    },
    ...(closed ? { manual_closure: pendingVerification ? manualClosure : {
      ...manualClosure,
      seats: [...seats.slice(0, 2), { ...seats[2], person_id: null, display_name: null, batch_request_id: null }],
    } } : {}),
  };
}

function listRow({ id, requester, status, plan_hash, expired, expires_at, created_at,
  workflow_version, current_gate, can_decide, summary, business, manual_closure }: ReturnType<typeof request>) {
  return { id, requester, status, plan_hash, expired, expires_at, created_at,
    workflow_version, current_gate, can_decide, summary, business,
    ...(manual_closure ? { manual_closure } : {}) };
}

function fixture(identity = applicant, initiallyClosed = false, pendingVerification = true, includeThird = false) {
  let closed = initiallyClosed;
  const detail = (id: string) => request(id, id === originalId && closed, identity, id !== originalId || pendingVerification);
  const listing = () => {
    const items = [originalId, activeId].map(id => listRow(detail(id)));
    if (!includeThird) return { items };
    const third = listRow(detail(thirdId));
    return { items: [
      ...items.map(row => ({ ...row, manually_closed: row.id === originalId && closed })),
      {
        ...third,
        manually_closed: closed,
        summary: { ...third.summary, purpose: thirdPurpose },
        business: { ...third.business, title: thirdPurpose },
      },
    ] };
  };
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (url === closePath && method === 'POST' && identity.can_resolve && !closed) {
      closed = true;
      return detail(originalId);
    }
    if (method !== 'GET') throw new Error(`Unexpected ${method} ${url}`);
    if (url === `${procurement}/capabilities`) return {
      can_create: identity.can_create, can_resolve: identity.can_resolve,
      can_reconcile: identity.can_reconcile, can_authorize_recovery: identity.can_reconcile,
    };
    if (url === `${procurement}/requests` || url === approvals) return listing();
    if (url === `${procurement}/threshold`) return { threshold_cents: 500000, policy_version: 'test-policy' };
    if (url === `${procurement}/people`) return { department_id: 'engineering', items: seats.map(seat => ({
      id: seat.person_id, display_name: seat.display_name, department_id: 'engineering',
    })) };
    if (url === `${procurement}/catalog`) return { items: [{ item_id: itemId, name: 'CI 席位' }] };
    if (url === `${procurement}/available-licenses`) return { items: [] };
    for (const id of [originalId, activeId]) {
      if (url === detailPath(id)) return detail(id);
      if (url === `${procurement}/requests/${id}/manual-reviews`) return { items: [] };
      if (url.startsWith(`${detailPath(id)}/events?`)) return { items: [], has_more: false, next_cursor: 0 };
      if (url === `${detailPath(id)}/background`) return { job: null };
      if (url === `${detailPath(id)}/reconciliation`) return { status: 'not_required', events: [] };
      if (url === `/v1/workspace/requests/${id}/assistant-link`) return { conversation_id: null };
    }
    throw new Error(`Unexpected GET ${url}`);
  });
  async function workspace() {
    const view = track(mount(ProcurementWorkspace, { props: { api, identity } }));
    await flushPromises();
    return view;
  }
  return { api, detail, listing, workspace, recordClosure: () => { closed = true; } };
}

function listBelow(view: VueWrapper, title: string) {
  const heading = view.findAll('h2, h3').find(node => node.text() === title);
  expect(heading, `缺少「${title}」标题`).toBeDefined();
  // Match following-sibling::ul[1], as in the T15 browser check.
  let element = heading!.element.nextElementSibling;
  while (element && element.tagName !== 'UL') element = element.nextElementSibling;
  const list = view.findAll('ul').find(candidate => candidate.element === element);
  expect(list, `缺少「${title}」后的首个同级列表`).toBeDefined();
  return list!;
}

function activeList(view: VueWrapper) {
  return listBelow(view, '采购进度与待办');
}

async function openRequest(list: ReturnType<typeof activeList>, label: string) {
  const button = list.findAll('button').find(candidate => candidate.text().includes(label));
  expect(button, `列表中无法打开「${label}」`).toBeDefined();
  expect(button!.attributes('disabled')).toBeUndefined();
  await button!.trigger('click');
  await flushPromises();
}

const closureCommand = /^(人工结案|(?:确认|提交|执行)(?:人工)?结案)$/;
const restrictedCommand = /修改并重新报价|查看核对结果|核对本批分配|退回补[正充]|撤回|(?:取消|停止)后续办理|继续[处办]|继续授权|重新授权并继续|接着办|补充并重新确认|开始办理/;

function closureForm(view: VueWrapper) {
  return view.findAll('form').find(form => /结案/.test(`${form.attributes('aria-label') ?? ''} ${form.text()}`));
}

function expectReadOnly(view: VueWrapper) {
  const controls = view.findAll('button, summary, a').map(node => node.text());
  expect.soft(controls.filter(label => restrictedCommand.test(label) || closureCommand.test(label))).toEqual([]);
  expect.soft(view.find('[aria-label="分配已付席位"]').exists()).toBe(false);
  expect.soft(Boolean(closureForm(view))).toBe(false);
}

function expectClosedResult(view: VueWrapper) {
  const result = view.findComponent(ProcurementOutcome);
  expect(result.exists(), '应挂载真实采购结果组件').toBe(true);
  const text = result.get(outcome).text();
  expect.soft(view.text()).toContain('已人工结案');
  expect.soft(view.text()).toContain(reason);
  expect.soft(text).toMatch(/已交付\s*2\s*\/\s*3\s*席/);
  expect.soft(text).not.toMatch(/(?:已交付\s*3\s*\/\s*3)|全部交付|已按回执完成交付/);
  const rows = result.findAll('li, tr').map(row => row.text());
  for (const person of ['小林', '小周']) {
    expect.soft(rows.some(row => row.includes(person) && row.includes('已交付')), `${person} 的席位仍为已交付`).toBe(true);
  }
  expect.soft(rows.some(row => row.includes('小陈') && row.includes('结案时未核实')), '第三席必须标注结案时未核实').toBe(true);
}

it('授权处理人填写理由后一步提交原单人工结案，成功后切换为只读结果', async () => {
  const { api, workspace } = fixture(operator);
  const view = await workspace();
  await openRequest(activeList(view), purpose);
  expect(view.get(outcome).text()).toMatch(/已交付\s*2\s*\/\s*3\s*席.*待核对\s*1\s*席/);

  // Accept an inline form or a form revealed by the explicit closure action.
  if (!closureForm(view)) {
    const entry = view.findAll('button').find(button => closureCommand.test(button.text()));
    expect(entry, 'can_manual_close=true 时缺少人工结案入口').toBeDefined();
    await entry!.trigger('click');
  }
  const form = closureForm(view);
  expect(form, '人工结案入口必须提供填写理由的表单').toBeDefined();
  const field = form!.get<HTMLTextAreaElement | HTMLInputElement>('textarea, input:not([type="hidden"])');
  const writes = () => api.mock.calls.filter(([, init]) => (init?.method ?? 'GET') !== 'GET');
  await field.setValue(reason);
  expect(writes()).toHaveLength(0);
  const submit = form!.findAll('button').find(button => closureCommand.test(button.text()));
  expect(submit, '人工结案表单缺少确认按钮').toBeDefined();
  expect(submit!.attributes('disabled')).toBeUndefined();
  await form!.trigger('submit');
  await flushPromises();

  expect(writes().map(([url, init]) => [init?.method, url])).toEqual([['POST', closePath]]);
  const [, init] = writes()[0];
  expect(new Headers(init?.headers).get('Idempotency-Key')).toMatch(/^.{8,100}$/);
  expect(JSON.parse(String(init?.body))).toEqual({ reason });
  expect(view.text()).toContain(`申请 ${originalId}`);
  expectClosedResult(view);
  expectReadOnly(view);
  expect(activeList(view).text()).not.toContain(purpose);
});

it('没有详情结案资格的普通申请人只能查看未核实结果，不显示人工结案表单或按钮', async () => {
  const { api, workspace } = fixture();
  const view = await workspace();
  await openRequest(activeList(view), purpose);
  expect(view.get(outcome).text()).toContain('待核对 1 席');
  expect(view.findAll('button').some(button => closureCommand.test(button.text()))).toBe(false);
  expect(closureForm(view)).toBeUndefined();
  expect(api.mock.calls.some(([, init]) => (init?.method ?? 'GET') !== 'GET')).toBe(false);
});

it('采购待办首个列表只保留活跃项，已结案历史可按原单号重开详情', async () => {
  const { api, workspace, recordClosure } = fixture();
  const before = await workspace();
  expect(activeList(before).text()).toContain(purpose);
  expect(activeList(before).text()).toContain(activePurpose);

  recordClosure();
  const after = await workspace();
  const pending = activeList(after);
  expect.soft(pending.findAll('li')).toHaveLength(1);
  expect.soft(pending.text()).toContain(activePurpose);
  expect.soft(pending.text()).not.toContain(purpose);
  expect.soft(pending.text()).not.toContain(originalId);
  const historyList = listBelow(after, '已结案历史');
  expect(historyList.element).not.toBe(pending.element);
  expect(historyList.text()).not.toContain(activePurpose);
  await openRequest(historyList, originalId);
  expect(api).toHaveBeenCalledWith(detailPath(originalId));
  expect(after.text()).toContain(`申请 ${originalId}`);
  expectClosedResult(after);
  expectReadOnly(after);
});

it('家族结案后采购待办移除根单与第三席批次，历史只列带快照的根单', async () => {
  const { workspace, recordClosure } = fixture(applicant, false, true, true);
  const before = activeList(await workspace());
  expect(before.text()).toContain(purpose);
  expect(before.text()).toContain(thirdPurpose);
  expect(before.text()).toContain(activePurpose);

  recordClosure();
  const after = await workspace();
  const pending = activeList(after);
  expect.soft(pending.findAll('li')).toHaveLength(1);
  expect.soft(pending.text()).toContain(activePurpose);
  expect.soft(pending.text()).not.toContain(purpose);
  expect.soft(pending.text()).not.toContain(thirdPurpose);
  const historyList = listBelow(after, '已结案历史');
  expect(historyList.findAll('li')).toHaveLength(1);
  expect(historyList.get('button').text()).toBe(originalId);
  expect(historyList.text()).not.toContain(thirdPurpose);
});

it.each([
  { pendingVerification: false, refundable: true },
  { pendingVerification: true, refundable: false },
])('结案历史中的原付款退款入口遵循后端资格（待核对：$pendingVerification）', async ({ pendingVerification, refundable }) => {
  const { api, workspace } = fixture(applicant, true, pendingVerification);
  const view = await workspace();
  await openRequest(listBelow(view, '已结案历史'), originalId);
  expect(view.get(outcome).text()).toContain('已人工结案');
  expect(api).toHaveBeenCalledWith(detailPath(originalId));

  const form = view.findAll('form').find(candidate => candidate.findAll('h3').some(heading => heading.text() === '按原付款申请退款'));
  if (!refundable) {
    expect(form).toBeUndefined();
    return;
  }
  expect(form, '原付款订单仍符合退款资格时显示申请表单').toBeDefined();
  const order = form!.get<HTMLSelectElement>('select');
  expect(order.attributes('disabled')).toBeUndefined();
  expect(order.findAll('option').map(option => option.element.value)).toEqual([orderId]);
  await order.setValue(orderId);
  expect(order.element.value).toBe(orderId);
  expect(api.mock.calls.some(([, init]) => (init?.method ?? 'GET') !== 'GET')).toBe(false);
});

it('全局需关注排除结案家族，已关闭筛选保留根单与第三席批次', async () => {
  history.replaceState(null, '', '#/workspace/attention');
  const { api, listing } = fixture(applicant, true, true, true);
  // Exercise the attention predicate even when a closed row carries a recovery signal.
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    const body = url === `${approvals}/identity` ? applicant
      : url === '/v1/workspace/capabilities' ? { member_active: true, recommended_view: 'workspace' }
      : url === approvals ? { items: listing().items.map(row => ({ ...row, recovery_needed: true })) }
      : await api(url, init);
    return { ok: true, json: async () => body };
  });
  vi.stubGlobal('fetch', fetch);
  const view = track(mount(App));
  await view.get('#credential').setValue('vitest-identity');
  await view.get('.login-card').trigger('submit');
  await flushPromises();

  const rows = view.get('.request-rows');
  expect(rows.text()).toContain(activeId.slice(0, 8));
  expect.soft(rows.text()).not.toContain(originalId.slice(0, 8));
  expect.soft(rows.text()).not.toContain(thirdId.slice(0, 8));
  expect.soft(rows.findAll('li')).toHaveLength(1);
  const toggle = view.findAll('button').find(button => button.text().startsWith('工作台'));
  expect(toggle).toBeDefined();
  expect.soft(toggle!.attributes('title')).toBe('需关注 1 项');

  history.replaceState(null, '', '#/workspace/requests');
  window.dispatchEvent(new HashChangeEvent('hashchange'));
  await flushPromises();
  expect(view.get('.request-rows').findAll('li')).toHaveLength(3);
  await view.get('select[aria-label="按状态筛选"]').setValue('closed');
  const closedRows = view.findAll('.request-rows li');
  expect(closedRows).toHaveLength(2);
  expect(closedRows.map(row => row.get('small').text())).toEqual([originalId.slice(0, 8), thirdId.slice(0, 8)]);
  expect(closedRows.map(row => row.get('.badge').text())).toEqual(['已人工结案', '已人工结案']);
});

it('RequestDetail 经 BusinessSummary 与 ProcurementOutcome 保留两席交付并展示第三席结案时未核实', async () => {
  const { api, detail } = fixture(applicant, true);
  const view = track(mount(RequestDetail, {
    props: { selected: detail(originalId), identity: applicant, busy: false, api },
  }));
  await flushPromises();
  expect(view.findComponent(BusinessSummary).exists()).toBe(true);
  expectClosedResult(view);
  expectReadOnly(view);
});

it('助手与跟进面板刷新后移除旧续办引导，只保留打开原申请的操作', async () => {
  const { api: requests, detail, recordClosure } = fixture();
  const sid = '00000000-0000-4000-8000-000000000016';
  const conversations = '/v1/assistant/conversations';
  const conversationPath = `${conversations}/${sid}`;
  const unfinishedPath = `${conversationPath}/unfinished`;
  const followupPath = `${conversationPath}/followup/approval/${originalId}`;
  const requestRef = { kind: 'approval', id: originalId };
  const openLabel = '进入原办理流程核对';
  const remainingLabel = '核对保留效果与原补正流程';
  const open = { id: 'open_request', label: openLabel, requires_confirmation: false };
  const conversation = {
    id: sid, business_type: 'procurement', version: 1, expires_at: expires,
    turns: [], proposals: [], current_revision: null, latest_run: null,
    submissions: [{ business_key: originalId, request_ref: requestRef }],
  };
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const row = detail(originalId);
    const closed = Boolean(row.manual_closure);
    if (url === conversations) return { items: [conversation] };
    if (url === conversationPath) return conversation;
    if (url === `${conversationPath}/events`) return { items: [] };
    if (url === unfinishedPath) return { items: closed ? [] : [{
      request_ref: requestRef, business_type: 'procurement', target: purpose, state: 'blocked',
      case: 'needs_return', done: ['两席交付'], remaining: ['第三席核对'], href: `#/workspace/requests/${originalId}`,
    }] };
    if (url === followupPath || url.startsWith(`${followupPath}?cursor=`)) {
      const actions = closed ? [open] : [open, {
        id: 'review_remaining', label: remainingLabel, requires_confirmation: true,
      }];
      return {
        events: [], cursor: 'test-cursor', has_more: false, fact_version: closed ? 'closed' : 'active',
        facts: {
          request_ref: requestRef, plan_version: row.plan_hash, current_gate: null, corrections: [],
          business: row.business, remaining: closed ? null : { available: false }, allowed_actions: actions,
          progress: closed ? { state: 'manually_closed', label: '人工结案，保留实际效果' }
            : { state: 'blocked', label: '办理受阻，需核对' },
        },
        actions: actions.map(action => ({ ...action, token: `test-action-${action.id}` })),
      };
    }
    return requests(url, init);
  });
  const view = track(mount(AssistantConversation, { props: { api, conversationId: sid, capabilities: {} } }));
  await flushPromises();
  expect(view.get('[aria-label="未办完申请"]').text()).toContain('要接着办');
  const panel = view.findComponent(FollowupPanel);
  expect(panel.exists()).toBe(true);
  const actions = () => panel.findAll('button').map(button => button.text());
  expect(actions()).toContain(remainingLabel);

  recordClosure();
  await view.findAll('button').find(button => button.text() === '重新读取')!.trigger('click');
  await flushPromises();
  await panel.findAll('button').find(button => button.text() === '刷新办理进度')!.trigger('click');
  await flushPromises();
  expect(api.mock.calls.filter(([url]) => url === unfinishedPath)).toHaveLength(2);
  expect(api.mock.calls.filter(([url]) => url.startsWith(followupPath))).toHaveLength(2);
  expect(panel.get('.followup-status').text()).toBe('已人工结案，保留实际效果');
  expect(view.find('[aria-label="未办完申请"]').exists()).toBe(false);
  expect(view.text()).not.toMatch(/接着办剩余部分|本次只办理|核对保留效果与原补正流程|补正入口|剩余办理范围/);
  expect(actions().filter(label => !['刷新办理进度', '解释当前进度'].includes(label))).toEqual([openLabel]);
  expect(api.mock.calls.some(([url, init]) => url.includes('/actions/review_remaining') || (init?.method ?? 'GET') !== 'GET')).toBe(false);
});
