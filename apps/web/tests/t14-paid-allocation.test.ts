import { createHash } from 'node:crypto';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import App from '../src/App.vue';
import ProcurementWorkspace from '../src/ProcurementWorkspace.vue';
import { ApiError } from '../src/session';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const root = 'original-request';
const order = 'original-paid-order';
const proof = 'a'.repeat(64);
const path = `/v1/procurement/requests/${root}`;
const detailPath = `/v1/approval-requests/${root}`;
const form = '[aria-label="分配已付席位"]';
const recipients = ['emp', 'peer'];
const scope = { available: true, order_id: order, item_id: 'ci-seat' };
function original(count: number, allocationScope: object | undefined = scope) {
  return {
    id: root, requester: 'hr', status: 'blocked',
    snapshot: { procurement: { purpose: '研发', department_id: 'front', quotes: [{ item_id: 'ci-seat', quantity: 1 }] } },
    revision_scope: { payment_proof: proof, paid_cents: 16500 },
    allocation_scope: allocationScope,
    procurement_result: {
      status: count ? 'partially_delivered' : 'purchased_unassigned', orders: [order],
      expected_seats: 3, delivered_seats: count, pending_seats: 3 - count,
      deliveries: recipients.slice(0, count).map((person_id, i) => ({ person_id, seat_id: `seat-${i}`, receipt_key: `bind-${i}` })),
    },
  };
}
function fixture(row = original(1), ids = [row.id]) {
  const server = { row, previewError: '', submitError: '', status: 409, token: 'b'.repeat(64), stopped: '', lookupStatus: 0,
    lookupCode: '', quoteToken: 'confirmed-quote',
    policy: { threshold_cents: 500000, policy_version: 'p1' },
    people: recipients.map(id => ({ id, department_id: 'front', mapping_version: `mapping-${id}` })),
  };
  const stoppedResult = () => ({ id: 'old-batch', status: server.stopped, snapshot: { procurement: { allocation_order_id: order } } });
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/capabilities')) return { can_create: true };
    if (url.endsWith('/threshold')) return structuredClone(server.policy);
    if (url.endsWith('/people')) return { department_id: 'front', items: server.people.map(({ mapping_version, ...person }) =>
      new Headers(init?.headers).get('Include-Mapping-Version') === 'true' ? { ...person, mapping_version } : person) };
    if (url.startsWith('/v1/procurement/attempts/')) {
      if (server.lookupCode === 'network') throw new TypeError('Failed to fetch');
      if (server.lookupStatus) throw new ApiError('lookup refused', server.lookupStatus, server.lookupCode);
      return stoppedResult();
    }
    if (url.endsWith('/catalog')) return { items: [{ item_id: 'ci-seat', name: 'CI' }] };
    if (url.endsWith('/quote')) return { ...JSON.parse(String(init?.body)), quote: server.quoteToken,
      total_cents: 5500, valid_until: '2030-01-01T00:00:00Z' };
    if (init?.method === 'POST' && (url.endsWith('/requests') || url.endsWith('/refunds') || url.endsWith('/revise'))) {
      if (server.submitError === 'network') throw new TypeError('Failed to fetch');
      if (server.submitError) throw new ApiError('submit denied', server.status, server.submitError);
      if (!JSON.parse(String(init.body)).allocation_order_id) return structuredClone(server.row);
    }
    if (url.endsWith('/requests')) return { items: ids.map(id => ({ id })) };
    if (url.endsWith('/available-licenses')) return { items: [{ item_id: 'ci-seat', order_id: 'different-paid-order' }] };
    if (url === '/v1/approval-requests/old-batch') return { ...stoppedResult(), status: server.stopped || 'awaiting_approval' };
    if (url === `/v1/approval-requests/${server.row.id}`) return structuredClone(server.row);
    const requestPath = `/v1/procurement/requests/${server.row.id}`;
    if (url === requestPath + '/allocation-preview') {
      if (server.previewError) throw new ApiError('review denied', 409, server.previewError);
      const [line] = JSON.parse(String(init?.body)).lines;
      return { allocation_review: server.token, threshold_cents: 500000, policy_version: 'p1', paid_cents: 16500, approval_total_cents: 16500, remaining_payable_cents: 0, high_amount: false,
        reused_licenses: [{ order_id: order, item_id: line.item_id, quantity: line.quantity, assignee_ids: line.assignee_ids }] };
    }
    if (url === requestPath + '/revise') {
      if (server.stopped) return stoppedResult();
      server.row = original(server.row.procurement_result.delivered_seats, { available: false, reason: 'procurement_allocation_batch_in_progress' });
      return { id: 'new-batch' };
    }
    if (init?.method) throw Error(`unexpected ${init.method} ${url}`);
    return { items: [] };
  });
  async function reopen() {
    const view = mount(ProcurementWorkspace, { props: { api, identity: { tenant: 'test', id: 'hr' } },
      global: { stubs: { StageTimeline: true, CorrectionPanel: true, PlanDag: true } } });
    unmounts.push(() => view.unmount());
    await flushPromises();
    await view.findAll('button').find(b => b.text().includes(root))!.trigger('click');
    await flushPromises();
    return view;
  }
  return { api, server, reopen };
}
const unmounts: (() => void)[] = [];
afterEach(() => { unmounts.splice(0).forEach(fn => fn()); sessionStorage.clear(); });

it('reopens the same original at each receipt-backed count; listing another license never selects it', async () => {
  const { api, server, reopen } = fixture();
  for (const count of [0, 1, 2]) {
    server.row = original(count);
    const view = await reopen();
    const outcome = view.get('[aria-label="真实采购交付"]');
    expect(outcome.text()).toContain(`已交付 ${count} / 3 席`);
    expect(outcome.text()).toContain(`待交付 ${3 - count} 席`);
    expect(outcome.findAll('li').map(li => li.text())).toEqual(recipients.slice(0, count).map((p, i) => `使用人 ${p} · 席位 seat-${i} · 收据 bind-${i}`));
    expect(view.get(form).text()).toContain(order);
    expect(view.get(form).text()).toContain('165.00');
    unmounts.pop()!();
  }
  expect(api.mock.calls.filter(([url]) => url === detailPath)).toHaveLength(3);
  expect(api.mock.calls.filter(([, init]) => init?.method)).toHaveLength(0);
});

it('submits exactly the reviewed zero-payable batch when another binding still leaves capacity', async () => {
  const { api, server, reopen } = fixture(original(0));
  const view = await reopen();
  const batch = view.get(form);
  await batch.get('select').setValue(['peer']);
  expect(batch.get('[type="submit"]').attributes('disabled')).toBeDefined();
  await batch.get('[type="button"]').trigger('click');
  await flushPromises();
  const reviewed = api.mock.calls.find(([p]) => p === path + '/allocation-preview')![1]!;
  expect(JSON.parse(String(reviewed.body))).toMatchObject({ allocation_order_id: order, expected_total_cents: 0, payment_proof: proof,
    lines: [{ item_id: 'ci-seat', reuse_order_id: order, quantity: 1, assignee_ids: ['peer'] }] });
  expect(batch.text()).toContain('0.00');
  expect(batch.text()).toContain('主管');
  expect(api.mock.calls.some(([p]) => p.endsWith('/revise'))).toBe(false);
  server.row = original(1);
  await batch.trigger('submit');
  await flushPromises();
  const submitted = api.mock.calls.find(([p]) => p === path + '/revise')![1]!;
  expect(JSON.parse(String(submitted.body))).toEqual({ ...JSON.parse(String(reviewed.body)), allocation_review: server.token });
  expect(submitted.headers).toHaveProperty('Idempotency-Key');
  expect(view.find(form).exists()).toBe(false);
  expect(view.get('[aria-label="真实采购交付"]').text()).toContain('已交付 1 / 3 席');
});

it.each([
  ['procurement_allocation_unique_order_required', '唯一'],
  ['procurement_order_receipt_unproven', '收据'],
  ['procurement_existing_effects_require_original_reconciliation', '结果'],
  ['procurement_allocation_batch_in_progress', '上一批'],
  ['approval_read_forbidden', '无权查看'],
  ['procurement_department_forbidden', '无权为该部门分配'],
])('honors the original read-only decision %s, even when inventory has a matching item', async (reason, message) => {
  const { api, reopen } = fixture(original(1, { available: false, reason }));
  const view = await reopen();
  expect(view.get('[aria-label="分配状态"]').text()).toContain(message);
  expect(view.find(form).exists()).toBe(false);
  expect(api.mock.calls.some(([, init]) => init?.method)).toBe(false);
});

it.each([
  ['procurement_assignee_mapping_required', '账号'],
  ['procurement_assignee_already_licensed', '已持有'],
  ['procurement_reuse_license_capacity_changed', '剩余席位'],
])('does not confirm a rejected preview: %s', async (reason, message) => {
  const { server, api, reopen } = fixture();
  server.previewError = reason;
  const view = await reopen();
  const batch = view.get(form);
  await batch.get('select').setValue(['peer']);
  await batch.get('[type="button"]').trigger('click');
  await flushPromises();
  expect(view.get('[role="alert"]').text()).toContain(message);
  expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeDefined();
  expect(api.mock.calls.some(([url]) => url.endsWith('/revise'))).toBe(false);
});

async function reviewPeer(view: Awaited<ReturnType<ReturnType<typeof fixture>['reopen']>>) {
  const batch = view.get(form);
  await batch.get('select').setValue(['peer']);
  await batch.get('[type="button"]').trigger('click');
  await flushPromises();
  return batch;
}

it('keeps a matching review through a temporary active batch, but never submits while it is active', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  try {
    const { server, api, reopen } = fixture(original(0));
    const view = await reopen();
    await reviewPeer(view);
    server.row = original(0, { available: false, reason: 'procurement_allocation_batch_in_progress' });
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(view.find(form).exists()).toBe(false);
    server.row = original(1);
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeUndefined();
    await view.get(form).trigger('submit');
    await flushPromises();
    expect(api.mock.calls.filter(([url]) => url.endsWith('/revise'))).toHaveLength(1);
  } finally { vi.useRealTimers(); }
});

it.each(['mapping', 'policy_version', 'threshold_cents'])('invalidates a review on live %s drift without changing the frozen request', async field => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  try {
    const { server, reopen, api } = fixture();
    const view = await reopen();
    const batch = await reviewPeer(view);
    expect(batch.get('[type="submit"]').attributes('disabled')).toBeUndefined();
    const previous = structuredClone({ policy: server.policy, people: server.people });
    if (field === 'mapping') server.people[1].mapping_version = 'relinked';
    else if (field === 'policy_version') server.policy.policy_version = 'p2';
    else server.policy.threshold_cents = 10000;
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeDefined();
    Object.assign(server, previous);
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeDefined();
    await view.get(form).trigger('submit');
    expect(api.mock.calls.filter(([url]) => url.endsWith('/revise'))).toHaveLength(0);
  } finally { vi.useRealTimers(); }
});

it('requires a reviewed server binding; a preview without it cannot confirm', async () => {
  const { server, reopen } = fixture();
  server.token = '';
  const view = await reopen();
  await reviewPeer(view);
  expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeDefined();
});

it.each([
  ['procurement_reuse_license_unqualified', false, '过期'],
  ['approval_policy_denied', true, '无权'],
] as const)('polling and reopening show why a reviewed original is now read-only: %s', async (reason, forbidden, message) => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  try {
    const { server, api, reopen } = fixture();
    let view = await reopen();
    const batch = await reviewPeer(view);
    expect(batch.get('[type="submit"]').attributes('disabled')).toBeUndefined();
    server.row = original(1, { available: false, reason, ...(forbidden ? { forbidden } : {}) });
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    const check = () => {
      expect(view.find(form).exists()).toBe(false);
      expect(view.get('[aria-label="分配状态"]').text()).toContain(message);
      expect(view.get('[aria-label="真实采购交付"]').text()).toContain('已交付 1 / 3 席');
      expect(writes(api)).toHaveLength(0);
    };
    check();
    unmounts.pop()!();
    view = await reopen();
    check();
  } finally { vi.useRealTimers(); }
});

it('starts a fresh attempt after a submitted batch was stopped and capacity reopened', async () => {
  const { server, api, reopen } = fixture();
  const view = await reopen();
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  server.row = original(1);
  await view.findAll('button').find(b => b.text().includes(root))!.trigger('click');
  await flushPromises();
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const keys = api.mock.calls.filter(([url]) => url.endsWith('/revise')).map(([, init]) => new Headers(init!.headers).get('Idempotency-Key'));
  expect(keys).toHaveLength(2);
  expect(new Set(keys).size).toBe(2);
});

it.each([
  [400, 'untranslated_reason'], [403, 'approval_read_forbidden'], [404, 'approval_not_found'],
  [409, 'stage_checkpoint_inconsistent'], [409, 'untranslated_reason'],
  [403, 'approval_authority_revoked'], [403, 'approval_policy_denied'],
  [409, 'procurement_attempt_in_progress'], [404, 'procurement_attempt_not_committed'],
  [409, 'procurement_operation_key_conflict'], [409, 'creation_key_payload_mismatch'],
  [503, 'procurement_quote_changed_or_expired'], [503, 'procurement_operation_committed_result_unavailable'],
] as const)('recovers an uncertain POST %i %s after reload without a second key', async (status, code) => {
  const { server, api, reopen } = fixture();
  server.status = status; server.submitError = code;
  let view = await reopen();
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const [key] = writes(api);
  expect(key).toBeTruthy();
  expect(view.get(recovery).text()).toContain(key);
  unmounts.pop()!();
  view = await reopen();
  server.submitError = '';
  server.token = 'c'.repeat(64); // Changed confirmation remains fenced after reload.
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  expect(writes(api)).toEqual([key]);
  await view.get(recovery).get('button').trigger('click');
  await flushPromises();
  expect(api.mock.calls.filter(([url]) => url === `/v1/procurement/attempts/${key}`)).toHaveLength(1);
  expect(view.get('article h3').text()).toContain('old-batch');
  expect(writes(api)).toEqual([key]);
});

it.each([
  [422, 'untranslated_reason'], [409, 'procurement_allocation_review_changed'],
  [409, 'procurement_allocation_unique_order_required'], [409, 'procurement_revision_already_replaced'],
  [409, 'procurement_order_receipt_unproven'], [409, 'procurement_existing_effects_require_original_reconciliation'],
  [409, 'procurement_allocation_batch_in_progress'], [409, 'procurement_payment_changed'],
  [409, 'procurement_assignee_already_licensed'], [409, 'procurement_assignee_mapping_required'],
  [403, 'procurement_department_forbidden'], [403, 'procurement_assignee_forbidden'],
  [422, 'procurement_assignee_quantity_invalid'], [409, 'procurement_reuse_license_capacity_changed'],
  [409, 'procurement_reuse_license_unqualified'], [409, 'procurement_revision_target_exceeds_paid_license'],
  [409, 'procurement_paid_item_requires_original_license_reuse'],
] as const)('releases a fresh key after pre-write refusal %i %s', async (status, code) => {
  const { server, api, reopen } = fixture();
  server.status = status; server.submitError = code;
  let view = await reopen();
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  expect(view.find(recovery).exists()).toBe(false);
  unmounts.pop()!();
  view = await reopen();
  expect(view.find(recovery).exists()).toBe(false);
  server.submitError = '';
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const keys = writes(api);
  expect(keys).toHaveLength(2);
  expect(keys[1]).not.toBe(keys[0]);
});

const recovery = '[aria-label="操作恢复"]';
const writes = (api: ReturnType<typeof fixture>['api'], route = path + '/revise') => api.mock.calls
  .filter(([url, init]) => url === route && init?.method === 'POST')
  .map(([, init]) => new Headers(init!.headers).get('Idempotency-Key'));
const storedAttempts = () => JSON.parse(sessionStorage.getItem('caseflow:p7:attempt:test:hr') || '[]');

it.each([
  [422, 'invalid_form'], [409, 'procurement_quote_changed_or_expired'],
] as const)('ordinary create %i %s releases the key for a new confirmed quote', async (status, code) => {
  const { server, api, reopen } = fixture();
  const view = await reopen();
  const purchase = view.get('form[aria-busy]');
  await purchase.get('[name="purpose"]').setValue('研发');
  await purchase.get('[aria-label="商品"]').setValue('ci-seat');
  const quote = purchase.findAll('button').find(b => b.text() === '获取可信报价')!;
  await quote.trigger('click'); await flushPromises();
  server.status = status; server.submitError = code;
  await purchase.trigger('submit'); await flushPromises();
  const route = '/v1/procurement/requests';
  const [key] = writes(api, route);
  expect(key).toBeTruthy();
  expect(storedAttempts()).toEqual([]);
  server.submitError = ''; server.quoteToken = 'new-quote';
  await quote.trigger('click'); await flushPromises();
  await purchase.trigger('submit'); await flushPromises();
  const keys = writes(api, route);
  expect(keys).toHaveLength(2);
  expect(keys[1]).not.toBe(key);
  expect(view.get('[role="status"]').text()).toContain('已提交');
});

it.each([false, true])('legacy T13 refusal clears the quote; uncertain=%s controls key retention', async uncertain => {
  const { api, server, reopen } = fixture();
  const view = await reopen();
  await view.findAll('button').find(b => b.text() === '修改并重新报价')!.trigger('click');
  const purchase = view.get('form[aria-busy]');
  const quote = purchase.findAll('button').find(b => b.text() === '获取可信报价')!;
  await quote.trigger('click'); await flushPromises();
  if (uncertain) {
    server.submitError = 'network';
    await purchase.trigger('submit'); await flushPromises();
  }
  server.submitError = 'procurement_revision_target_exceeds_paid_license';
  await purchase.trigger('submit'); await flushPromises();
  const [key] = writes(api);
  expect(key).toBeTruthy();
  expect(view.get('[role="alert"]').text()).toContain('修订未提交');
  expect(purchase.findAll('button').find(b => b.text() === '确认报价并提交')!.attributes('disabled')).toBeDefined();
  expect(storedAttempts().map((a: {key: string}) => a.key)).toEqual(uncertain ? [key] : []);
  server.submitError = ''; server.quoteToken = 'new-quote';
  await quote.trigger('click'); await flushPromises();
  await purchase.trigger('submit'); await flushPromises();
  if (uncertain) {
    expect(writes(api)).toEqual([key, key]);
    expect(view.get('[role="alert"]').text()).toContain('不能换键');
  } else {
    expect(writes(api)).toHaveLength(2);
    expect(writes(api)[1]).not.toBe(key);
  }
});

it.each(['422', 'refund_exceeds_payment', 'network'])('refund %s handles a re-confirmation with the correct key', async code => {
  const { api, server, reopen } = fixture();
  const view = await reopen();
  const refund = view.findAll('form').find(f => f.text().includes('按原付款申请退款'))!;
  await refund.get('input').setValue(100);
  await refund.get('textarea').setValue('退款原因');
  server.submitError = code; server.status = code === '422' ? 422 : 409;
  await refund.trigger('submit'); await flushPromises();
  const route = path + '/refunds';
  const [key] = writes(api, route);
  expect(key).toBeTruthy();
  if (code === 'network') expect(storedAttempts()).toMatchObject([{ key, uncertain: true }]);
  else expect(storedAttempts()).toEqual([]);
  server.submitError = '';
  await refund.trigger('submit'); await flushPromises();
  expect(writes(api, route)).toHaveLength(2);
  expect(writes(api, route)[1] === key).toBe(code === 'network');
});

it('lookup is read-only even when the original body is still in memory', async () => {
  const { api, server, reopen } = fixture();
  const view = await reopen();
  server.submitError = 'network';
  await (await reviewPeer(view)).trigger('submit'); await flushPromises();
  const [key] = writes(api);
  server.lookupStatus = 404; server.lookupCode = 'procurement_attempt_not_committed';
  await view.get(recovery).get('button').trigger('click'); await flushPromises();
  expect(api.mock.calls).toContainEqual([`/v1/procurement/attempts/${key}`]);
  expect(writes(api)).toEqual([key]);
});

it('explicitly retries an unreachable POST after reload only for the same UTF-8 fingerprint', async () => {
  const other = 'other-original';
  const row = original(0);
  row.snapshot.procurement.purpose = '研发用途𠮷';
  const { api, server, reopen } = fixture(row, [root, other]);
  let view = await reopen();
  server.submitError = 'network';
  await (await reviewPeer(view)).trigger('submit'); await flushPromises();
  const [key] = writes(api);
  const submitted = api.mock.calls.find(([p]) => p === path + '/revise')![1]!;
  const signature = JSON.stringify({ path: path + '/revise', body: JSON.parse(String(submitted.body)) });
  const fingerprint = createHash('sha256').update(signature, 'utf8').digest('hex');
  const stored = [{ key, path: path + '/revise', fingerprint, uncertain: true }];
  // Exact storage schema: neither the signature, the purpose nor recipient IDs survive reload.
  expect.soft(storedAttempts()).toEqual(stored);
  unmounts.pop()!(); view = await reopen();
  server.lookupStatus = 404; server.lookupCode = 'procurement_attempt_not_committed';
  await view.get(recovery).get('button').trigger('click'); await flushPromises();
  expect(api.mock.calls).toContainEqual([`/v1/procurement/attempts/${key}`]);
  expect.soft(storedAttempts()).toEqual(stored);
  server.submitError = '';
  const token = server.token;
  const batch = view.get(form);
  await batch.get('select').setValue(['emp']);
  await batch.get('[type="button"]').trigger('click'); await flushPromises();
  await batch.trigger('submit'); await flushPromises();
  expect(writes(api)).toEqual([key]);
  server.token = 'c'.repeat(64);
  await (await reviewPeer(view)).trigger('submit'); await flushPromises();
  expect(view.get('[role="alert"]').text()).toContain('不能换键');
  expect(writes(api)).toEqual([key]);
  server.row = { ...row, id: other };
  await view.findAll('button').find(b => b.text().includes(other))!.trigger('click'); await flushPromises();
  await (await reviewPeer(view)).trigger('submit'); await flushPromises();
  const otherKeys = writes(api, `/v1/procurement/requests/${other}/revise`);
  expect(otherKeys).toHaveLength(1); expect(otherKeys[0]).not.toBe(key);
  server.row = row; server.token = token;
  await view.findAll('button').find(b => b.text().includes(root))!.trigger('click'); await flushPromises();
  await (await reviewPeer(view)).trigger('submit'); await flushPromises();
  expect(writes(api)).toEqual([key, key]);
  expect(view.get('[role="status"]').text()).toContain('本批已提交');
  expect(storedAttempts().find((a: {key: string}) => a.key === key)).toEqual({
    key, path: path + '/revise', fingerprint, resultId: 'new-batch',
  });
});

it('blocks a changed review after a lost POST on the same page, not an identical retry or another original', async () => {
  const other = 'another-request';
  const { server, api, reopen } = fixture(original(1), [root, other]);
  const view = await reopen();
  const token = server.token;
  server.submitError = 'network';
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const [key] = writes(api);
  expect(key).toBeTruthy();
  server.token = 'c'.repeat(64);
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  expect(writes(api)).toEqual([key]);
  expect(view.get('[role="alert"]').text()).toContain('不能换键');
  server.token = token;
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  expect(writes(api)).toEqual([key, key]);
  server.row = { ...original(1), id: other };
  server.submitError = '';
  await view.findAll('button').find(b => b.text().includes(other))!.trigger('click');
  await flushPromises();
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const calls = api.mock.calls.filter(([url]) => url === `/v1/procurement/requests/${other}/revise`);
  expect(calls).toHaveLength(1);
  const otherKey = new Headers(calls[0][1]?.headers).get('Idempotency-Key');
  expect(otherKey).toBeTruthy();
  expect(otherKey).not.toBe(key);
  expect(view.get(recovery).text()).toContain(key);
});

it('preserves the original key when a lost POST is replayed and denied', async () => {
  const { api, server, reopen } = fixture();
  let view = await reopen();
  const storageKey = 'caseflow:p7:attempt:test:hr';
  server.submitError = 'network';
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const [key] = writes(api);
  expect(key).toBeTruthy();
  expect(view.get(recovery).text()).toContain(key);
  server.submitError = 'approval_policy_denied'; server.status = 403;
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  expect(writes(api)).toEqual([key, key]);
  expect(JSON.parse(sessionStorage.getItem(storageKey)!)).toEqual([
    { key, path: path + '/revise', fingerprint: expect.stringMatching(/^[0-9a-f]{64}$/), uncertain: true },
  ]);
  unmounts.pop()!();
  view = await reopen();
  expect(view.get(recovery).text()).toContain(key);
  server.stopped = 'cancelled';
  await view.get(recovery).get('button').trigger('click');
  await flushPromises();
  expect(api.mock.calls.filter(([url]) => url === `/v1/procurement/attempts/${key}`)).toHaveLength(1);
  expect(view.get('[role="status"]').text()).toContain('已取消');
  expect(view.find(recovery).exists()).toBe(false);
  expect(writes(api)).toEqual([key, key]);
});

it('restores an unresolved original key even when its prior page did not record the POST outcome', async () => {
  const { api, server, reopen } = fixture();
  const key = 'legacy-unresolved-key';
  const stored = { key, path: path + '/revise' };
  const storageKey = 'caseflow:p7:attempt:test:hr';
  sessionStorage.setItem(storageKey, JSON.stringify([stored]));
  const view = await reopen();
  server.lookupStatus = 409; server.lookupCode = 'procurement_attempt_in_progress';
  await view.get(recovery).get('button').trigger('click');
  await flushPromises();
  expect(view.get(recovery).text()).toContain(key);
  expect(JSON.parse(sessionStorage.getItem(storageKey)!)).toEqual([{ ...stored, uncertain: true }]);
  expect(writes(api)).toHaveLength(0);
});

it.each([
  [400, 'bad_request'], [403, 'approval_policy_denied'], [404, 'procurement_attempt_not_committed'],
  [404, 'approval_not_found'], [409, 'conflict'], [422, 'invalid_business_key'], [408, 'timeout'],
  [429, 'rate_limit'], [503, 'unavailable'], [0, 'network'],
] as const)('lookup %i %s preserves the original key through reload and eventual recovery', async (status, code) => {
  const { server, api, reopen } = fixture();
  server.submitError = 'response_lost'; server.status = 503;
  const first = await reopen();
  await (await reviewPeer(first)).trigger('submit');
  await flushPromises();
  unmounts.pop()!();
  server.lookupStatus = status; server.lookupCode = code; server.submitError = '';
  const second = await reopen();
  await second.get(recovery).get('button').trigger('click');
  await flushPromises();
  const [key] = writes(api);
  expect(api.mock.calls.filter(([url]) => url === `/v1/procurement/attempts/${key}`)).toHaveLength(1);
  expect(second.get(recovery).text()).toContain(key);
  unmounts.pop()!();
  const next = await reopen();
  expect(next.get(recovery).text()).toContain(key);
  server.token = 'c'.repeat(64);
  await (await reviewPeer(next)).trigger('submit');
  await flushPromises();
  expect(writes(api)).toEqual([key]);
  server.lookupStatus = 0; server.lookupCode = '';
  await next.get(recovery).get('button').trigger('click');
  await flushPromises();
  expect(api.mock.calls.filter(([url]) => url === `/v1/procurement/attempts/${key}`)).toHaveLength(2);
  expect(next.get('article h3').text()).toContain('old-batch');
  expect(writes(api)).toEqual([key]);
});

it('releases the first submit key after a real App array-detail 422, including across reload', async () => {
  const { api } = fixture();
  const keys: string[] = [];
  const caps = capabilityFixture({ businesses: employeeBusinesses, can_request_procurement: true });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('/identity')) return Response.json({ id: 'hr', tenant: 'test', role: 'hr', can_create: true });
    if (url === '/v1/workspace/capabilities') return Response.json(caps);
    if (url === path + '/revise') {
      keys.push(new Headers(init?.headers).get('Idempotency-Key')!);
      if (keys.length === 1) return Response.json({ detail: [{ loc: ['body', 'lines'], msg: '人员填写不正确' }] }, { status: 422 });
    }
    return Response.json(await api(url, init));
  });
  const url = location.href;
  history.replaceState(null, '', '#/workspace/procurement');
  async function openApp() {
    const app = mount(App, { global: { stubs: { StageTimeline: true, CorrectionPanel: true, PlanDag: true } } });
    unmounts.push(() => app.unmount());
    await app.get('#credential').setValue('test');
    await app.get('.login-card').trigger('submit');
    await flushPromises();
    const view = app.getComponent(ProcurementWorkspace);
    await view.findAll('button').find(b => b.text().includes(root))!.trigger('click');
    await flushPromises();
    return view;
  }
  try {
    let view = await openApp();
    await (await reviewPeer(view)).trigger('submit');
    await flushPromises();
    expect(view.get('[role="alert"]').text()).toContain('商品行未通过校验');
    expect(view.get('[role="alert"]').text()).not.toMatch(/lines|人员填写不正确/);
    expect(view.find(recovery).exists()).toBe(false);
    unmounts.pop()!();
    view = await openApp();
    expect(view.find(recovery).exists()).toBe(false);
    await (await reviewPeer(view)).trigger('submit');
    await flushPromises();
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).not.toBe(keys[0]);
  } finally {
    vi.unstubAllGlobals();
    history.replaceState(null, '', url);
  }
});

const stoppedCases = [
  ['rejected', '已拒绝'], ['cancelled', '已取消'], ['expired', '已过期'], ['blocked', '受阻'],
].flatMap(([status, label]) => ['replay', 'lookup'].map(route => [status, route, label]));
it.each(stoppedCases)('reports a lost-response %s batch on %s and requires a fresh confirmation', async (status, route, label) => {
  const { server, api, reopen } = fixture();
  let view = await reopen();
  server.submitError = 'response_lost'; server.status = 503;
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  server.submitError = ''; server.stopped = status;
  if (route === 'lookup') { unmounts.pop()!(); view = await reopen(); }
  const beforeReads = api.mock.calls.filter(([url]) => url === detailPath).length;
  if (route === 'lookup') await view.get(recovery).get('button').trigger('click');
  else await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  const [key] = writes(api);
  expect(writes(api)).toEqual(route === 'lookup' ? [key] : [key, key]);
  expect(view.text()).not.toContain('本批已提交审批');
  expect(view.get('[role="status"]').text()).toContain(label);
  expect(view.get('[role="status"]').text()).toContain('重新核对');
  expect(view.find(recovery).exists()).toBe(false);
  expect(api.mock.calls.filter(([url]) => url === detailPath).length).toBeGreaterThan(beforeReads);
  expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeDefined();
  unmounts.pop()!();
  view = await reopen();
  expect(view.find(recovery).exists()).toBe(false);
  server.stopped = '';
  await (await reviewPeer(view)).trigger('submit');
  await flushPromises();
  expect(writes(api).at(-1)).not.toBe(key);
});

it('after a stale confirmation re-reads the original, without retrying or opening a child', async () => {
  const { server, api, reopen } = fixture(original(0));
  const view = await reopen();
  const batch = view.get(form);
  await batch.get('select').setValue(['emp']);
  await batch.get('[type="button"]').trigger('click');
  await flushPromises();
  server.row = original(1);
  server.submitError = 'procurement_assignee_already_licensed';
  await batch.trigger('submit');
  await flushPromises();
  expect(view.get('[role="alert"]').text()).toContain('已持有');
  expect(view.get('[aria-label="真实采购交付"]').text()).toContain('bind-0');
  expect(view.get(form).get('[type="submit"]').attributes('disabled')).toBeDefined();
  expect(api.mock.calls.filter(([, init]) => init?.method).map(([url]) => url)).toEqual([path + '/allocation-preview', path + '/revise']);
  expect(api.mock.calls.filter(([url]) => url === detailPath)).toHaveLength(2);
});
