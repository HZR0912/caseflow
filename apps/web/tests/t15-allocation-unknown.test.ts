import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import ProcurementWorkspace from '../src/ProcurementWorkspace.vue';
import { ApiError } from '../src/session';

const root = 'original-request';
const other = 'another-request';
const order = 'original-paid-order';
const itemId = 'ci-seat';
const procurementPath = '/v1/procurement';
const requestsPath = `${procurementPath}/requests`;
const checkPath = `${requestsPath}/${root}/allocation-check`;
const detailPath = (id: string) => `/v1/approval-requests/${id}`;
const purposeFor = (id: string) => id === root ? '研发工具席位' : '财务工具席位';
const form = '[aria-label="分配已付席位"]';
const outcome = '[aria-label="真实采购交付"]';
const allocationStatus = '[aria-label="分配状态"]';
const unavailable = '供应方暂不可核实，待核对席位保持不变，未重发分配。';
const pendingRecipient = {
  person_id: 'peer', display_name: '小陈', batch_request_id: 'allocation-batch',
  step_id: 'bind-peer', item_id: itemId, order_id: order,
};
const unmounts: (() => void)[] = [];

afterEach(() => {
  unmounts.splice(0).forEach(unmount => unmount());
  vi.useRealTimers();
  vi.restoreAllMocks();
  sessionStorage.clear();
});

function original(id: string, delivered: number, pendingVerification = false, countsKnown = true) {
  const delivery = {
    status: pendingVerification ? 'needs_reconciliation' : 'partially_delivered',
    orders: [order], expected_seats: 3, delivered_seats: delivered,
    ...(countsKnown ? { pending_seats: 3 - delivered - Number(pendingVerification) } : {}),
    deliveries: ['emp', 'peer'].slice(0, delivered).map(person_id => ({
      person_id, seat_id: `seat-${person_id}`, receipt_key: `key-${person_id}`,
    })),
    ...(pendingVerification ? { pending_verification: [pendingRecipient], pending_verification_seats: 1 } : {}),
  };
  return {
    id, requester: 'hr', status: 'blocked', gates: [],
    summary: { purpose: purposeFor(id) },
    snapshot: { procurement: { purpose: '研发', quotes: [{ item_id: itemId, quantity: 3 }] } },
    revision_scope: { payment_proof: 'a'.repeat(64), paid_cents: 16500 },
    ...(pendingVerification ? { can_check_allocation: true } : {}),
    allocation_scope: pendingVerification
      ? { available: false, reason: 'procurement_existing_effects_require_original_reconciliation' }
      : { available: true, order_id: order, item_id: itemId },
    procurement_result: delivery,
    business: { title: `采购 ${id}`, delivery, fields: [] },
  };
}

function fixture(identityId = 'hr', capabilities: Record<string, boolean> = { can_create: true }) {
  const rows = new Map<string, ReturnType<typeof original> & { can_revise?: boolean; refundable_orders?: string[] }>([
    [root, original(root, 1, true)], [other, original(other, 0)],
  ]);
  const listRequests = vi.fn(async () => ({ items: [...rows.values()] }));
  const check = vi.fn<() => Promise<unknown>>();
  const detailErrors = new Map<string, ApiError>();
  const readErrors = new Map<string, ApiError>();
  const availableLicenses = vi.fn(() => [] as { order_id: string; item_id: string; available: number }[]);
  const saveStorage = vi.spyOn(Storage.prototype, 'setItem');
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST' && url === checkPath) return check();
    if (init?.method && init.method !== 'GET') throw Error(`unexpected ${init.method} ${url}`);
    if (readErrors.has(url)) throw readErrors.get(url);
    if (url === `${procurementPath}/capabilities`) return { ...capabilities };
    if (url === `${procurementPath}/threshold`) return { threshold_cents: 500000, policy_version: 'p1' };
    if (url === requestsPath) return listRequests();
    if (url === `${procurementPath}/people`) return { department_id: 'front', items: [{ id: 'peer', display_name: '小陈' }] };
    if (url === `${procurementPath}/available-licenses`) return { items: availableLicenses() };
    if (url === `${procurementPath}/catalog`) return { items: [{ item_id: itemId, name: 'CI 席位' }] };
    if (url.endsWith('/manual-reviews')) return { items: [] };
    if (detailErrors.has(url.slice('/v1/approval-requests/'.length)) && url.startsWith('/v1/approval-requests/')) {
      throw detailErrors.get(url.slice('/v1/approval-requests/'.length));
    }
    for (const [id, row] of rows) {
      if (url === detailPath(id)) return structuredClone(row);
      if (url === `${detailPath(id)}/events?after=0&limit=200`) return { items: [], has_more: false, next_cursor: 0 };
    }
    throw Error(`unexpected GET ${url}`);
  });

  async function open(view: VueWrapper, id: string) {
    const button = view.findAll('button').find(button => button.text().includes(purposeFor(id)));
    expect(button, `request ${id} is available to open`).toBeDefined();
    expect(button!.attributes('disabled')).toBeUndefined();
    await button!.trigger('click');
    await flushPromises();
  }

  async function reopen() {
    const view = mount(ProcurementWorkspace, {
      props: { api, identity: { tenant: 'test', id: identityId } },
    });
    unmounts.push(() => view.unmount());
    await flushPromises();
    saveStorage.mockClear(); // Initial load normalizes the existing attempt cache.
    await open(view, root);
    return view;
  }

  function expectOnlyChecks(count: number) {
    const mutations = api.mock.calls.filter(([, init]) => init?.method && init.method !== 'GET');
    expect(mutations).toHaveLength(count);
    for (const [url, init] of mutations) {
      expect(url).toBe(checkPath);
      expect(init?.method).toBe('POST');
      expect(init?.body).toBeUndefined();
      expect(new Headers(init?.headers).has('Idempotency-Key')).toBe(false);
    }
    expect(api.mock.calls.some(([url]) => url.endsWith('/allocation-preview') || url.startsWith(`${procurementPath}/attempts/`))).toBe(false);
    expect(saveStorage).not.toHaveBeenCalled();
  }

  return { api, check, rows, open, reopen, expectOnlyChecks, availableLicenses, detailErrors, readErrors, listRequests };
}

type View = Awaited<ReturnType<ReturnType<typeof fixture>['reopen']>>;

function checkButton(view: View) {
  const button = view.get(allocationStatus).findAll('button').find(button => button.text() === '查看核对结果');
  expect(button, '待核对时显示“查看核对结果”').toBeDefined();
  expect(button!.attributes('type')).toBe('button');
  return button!;
}

function reviseButton(view: View) {
  return view.findAll('button').find(button => button.text() === '修改并重新报价');
}

function expectPending(view: View) {
  const delivery = view.get(outcome);
  expect(delivery.text()).toContain('已交付 1 / 3 席');
  expect(delivery.text()).toContain('待核对 1 席');
  expect(delivery.text()).toContain('待指定 1 席');
  expect(delivery.text()).not.toContain('待交付');
  expect(delivery.findAll('li').map(row => row.text())).toEqual([
    '使用人 emp · 席位 seat-emp · 收据 key-emp',
    expect.stringContaining('小陈待核对 1 席'),
  ]);
  expect(delivery.text()).toContain('不计入已交付或可分配');
  expect(delivery.text()).toContain('不会重发分配');
  expect(view.find(form).exists()).toBe(false);
}

it.each([
  { kind: '直接采购原单', seats: 1, recipients: [pendingRecipient], reuse: false, child: false },
  { kind: '独立复用单', seats: 1, recipients: [], reuse: true, child: false },
  { kind: '关联分配批次', seats: 0, recipients: [pendingRecipient], reuse: true, child: true },
])('$kind 存在待核对席位时不显示修改并重新报价', async ({ seats, recipients, reuse, child }) => {
  const { rows, reopen, expectOnlyChecks } = fixture();
  const row = original(root, 1, true);
  const procurement = {
    ...row.snapshot.procurement,
    ...(reuse ? { quotes: [], reused_licenses: [{ order_id: order, item_id: itemId, quantity: 1 }] } : {}),
    ...(child ? { allocation_order_id: order } : {}),
  };
  const procurementResult = { ...row.procurement_result, pending_verification_seats: seats, pending_verification: recipients };
  rows.set(root, {
    ...row, snapshot: { procurement }, procurement_result: procurementResult,
    business: { ...row.business, delivery: procurementResult },
  });

  const view = await reopen();
  expect(view.get(outcome).exists()).toBe(true);
  expect(reviseButton(view)).toBeUndefined();
  expect(view.findAll('h2').some(heading => heading.text() === '重新报价与确认')).toBe(false);
  expectOnlyChecks(0);
});

it.each([
  ['出现待核对席位', true, true],
  ['服务端撤销修订资格', true, false],
  ['撤销创建权限', false, true],
  ['缺少创建权限字段', undefined, undefined],
] as const)('轮询发现%s时关闭已打开的修订表单，解锁后不恢复旧编辑', async (cause, canCreate, canRevise) => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  const capabilities: Record<string, boolean> = { can_create: true };
  const { rows, reopen, expectOnlyChecks } = fixture('hr', capabilities);
  const eligible = { ...original(root, 1), can_revise: canRevise === undefined ? undefined : true };
  rows.set(root, eligible);
  const view = await reopen();
  const heading = () => view.get('form h2').text();
  await reviseButton(view)!.trigger('click');
  expect(heading()).toBe('重新报价与确认');
  await view.get('[name="purpose"]').setValue('不用保留的修改');
  await view.get('[aria-label="数量"]').setValue(2);

  const pending = cause === '出现待核对席位';
  if (canCreate === undefined) delete capabilities.can_create;
  else capabilities.can_create = canCreate;
  rows.set(root, { ...original(root, 1, pending), can_revise: canRevise });
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  if (pending) expectPending(view);
  expect(reviseButton(view)).toBeUndefined();
  if (canCreate) {
    expect(heading()).toBe('提交采购申请');
    expect(view.get<HTMLTextAreaElement>('[name="purpose"]').element.value).toBe('');
  } else {
    expect(view.find('[name="purpose"]').exists()).toBe(false);
  }

  capabilities.can_create = true;
  rows.set(root, eligible);
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(heading()).toBe('提交采购申请');
  expect(view.get<HTMLTextAreaElement>('[name="purpose"]').element.value).toBe('');
  await reviseButton(view)!.trigger('click');
  expect(heading()).toBe('重新报价与确认');
  expect(view.get<HTMLTextAreaElement>('[name="purpose"]').element.value).toBe('研发');
  expect(view.get<HTMLInputElement>('[aria-label="数量"]').element.value).toBe('3');
  expectOnlyChecks(0);
});

it('重开待核对原单时分别展示已交付、待核对和待指定席位，不发送写请求', async () => {
  const { api, reopen, expectOnlyChecks } = fixture();
  for (let i = 0; i < 2; i++) {
    const view = await reopen();
    expectPending(view);
    expect(checkButton(view).attributes('disabled')).toBeUndefined();
    unmounts.pop()!();
  }
  expect(api.mock.calls.filter(([url]) => url === detailPath(root))).toHaveLength(2);
  expectOnlyChecks(0);
});

it('只读查看者保留待核对提示但没有操作按钮', async () => {
  const { rows, reopen, expectOnlyChecks } = fixture('lead', { can_create: true });
  rows.get(root)!.can_check_allocation = false;
  const view = await reopen();
  expect(view.get(allocationStatus).text()).toContain('待核对席位暂不可分配');
  expect(view.get(allocationStatus).find('button').exists()).toBe(false);
  expectPending(view);
  expectOnlyChecks(0);
});

it('具备两项核对权限的非申请人可以核对', async () => {
  const { check, rows, reopen, expectOnlyChecks } = fixture('security', {
    can_reconcile: true, can_authorize_recovery: true,
  });
  const view = await reopen();
  check.mockImplementation(async () => {
    const latest = original(root, 2);
    rows.set(root, latest);
    return { ...latest, verification: { outcome: 'verified_delivered' } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.text()).toContain('已核实交付成功');
  expectOnlyChecks(1);
});

it.each([false, true])('申请人具备全局核对权限时仍按详情授权控制核对按钮（%s）', async canCheckAllocation => {
  const { check, rows, reopen, expectOnlyChecks } = fixture('hr', {
    can_reconcile: true, can_authorize_recovery: true,
  });
  rows.get(root)!.can_check_allocation = canCheckAllocation;
  const view = await reopen();
  expectPending(view);
  if (!canCheckAllocation) {
    expect(view.text()).not.toContain('查看核对结果');
    expectOnlyChecks(0);
    return;
  }

  check.mockRejectedValue(new ApiError('unavailable', 503, 'procurement_allocation_verification_unavailable'));
  const button = checkButton(view);
  expect(button.attributes('disabled')).toBeUndefined();
  await button.trigger('click');
  await flushPromises();
  expect(view.get('[role="alert"]').text()).toBe(unavailable);
  expectOnlyChecks(1);
});

it('席位总数不可确认时仍显示小陈待核对并保留核对入口', async () => {
  const { rows, reopen, expectOnlyChecks } = fixture();
  rows.set(root, original(root, 0, true, false));
  const view = await reopen();
  const delivery = view.get(outcome);
  expect(delivery.text()).toContain('待核对 1 席');
  expect(delivery.get('[aria-label="待核对接收人"]').text()).toContain('小陈待核对 1 席');
  expect(delivery.text()).not.toMatch(/待指定|待交付/);
  expect(checkButton(view).attributes('disabled')).toBeUndefined();
  expect(view.find(form).exists()).toBe(false);
  expectOnlyChecks(0);
});

it('连续两次核对遇到 503，只显示暂不可核实并保留待核对席位', async () => {
  const { check, reopen, expectOnlyChecks } = fixture();
  check.mockRejectedValue(new ApiError('unavailable', 503, 'procurement_allocation_verification_unavailable'));
  const view = await reopen();
  for (let i = 1; i <= 2; i++) {
    await checkButton(view).trigger('click');
    await flushPromises();
    expect(view.get('[role="alert"]').text()).toBe(unavailable);
    expectPending(view);
    expectOnlyChecks(i);
  }
});

it.each([
  ['verified_delivered', 2, '已核实交付成功'],
  ['verified_not_committed', 1, '已核实本次分配未成功，该席位已恢复办理入口'],
] as const)('处理 %s 后刷新原单和可用许可，只恢复剩余席位的分配入口', async (result, delivered, notice) => {
  const { api, check, rows, reopen, expectOnlyChecks } = fixture();
  const view = await reopen();
  const callsBefore = api.mock.calls.length;
  check.mockImplementation(async () => {
    const latest = original(root, delivered);
    Object.assign(latest.procurement_result, { pending_verification: [], pending_verification_seats: 0 });
    rows.set(root, latest);
    return { ...latest, verification: { outcome: result, batch_request_id: 'allocation-batch', checked_steps: ['bind-peer'] } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  const delivery = view.get(outcome).text();
  expect(delivery).toContain(`已交付 ${delivered} / 3 席`);
  expect(delivery).toContain(`待交付 ${3 - delivered} 席`);
  expect(delivery).not.toContain('待核对 1 席');
  expect(view.text()).not.toContain('查看核对结果');
  expect(view.text()).toContain(notice);
  expect(view.get(form).text()).toContain(`待交付 ${3 - delivered} 席`);
  expect(api.mock.calls.slice(callsBefore).map(([url]) => url)).toEqual(expect.arrayContaining([
    `${procurementPath}/requests`, `${procurementPath}/available-licenses`,
  ]));
  if (result === 'verified_not_committed') {
    const button = reviseButton(view);
    expect(button).toBeDefined();
    await button!.trigger('click');
    expect(view.get('form h2').text()).toBe('重新报价与确认');
    expect(view.get<HTMLSelectElement>('[aria-label="商品"]').element.value).toBe(itemId);
    expect(view.findAll('button').find(b => b.text() === '确认报价并提交')!.attributes('disabled')).toBeDefined();
  }
  expectOnlyChecks(1);
});

it.each([[403, 403], [403, 404], [404, 404]])('核对返回 %s、详情拒绝 %s 时清除无权查看的详情并刷新列表', async (status, detailStatus) => {
  const { api, check, rows, detailErrors, reopen, expectOnlyChecks } = fixture();
  const view = await reopen();
  const callsBefore = api.mock.calls.length;
  check.mockImplementation(async () => {
    rows.delete(root);
    detailErrors.set(root, new ApiError('detail no longer readable', detailStatus));
    throw new ApiError('detail no longer readable', status);
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.find(outcome).exists()).toBe(false);
  expect(view.find(form).exists()).toBe(false);
  expect(view.text()).not.toContain('查看核对结果');
  expect(view.text()).not.toContain(root);
  expect(view.text()).not.toContain(purposeFor(root));
  expect(view.get('[role="alert"]').text()).toBe('detail no longer readable');
  const urls = api.mock.calls.slice(callsBefore).map(([url]) => url);
  expect(urls).toEqual(expect.arrayContaining([
    detailPath(root), `${procurementPath}/capabilities`, requestsPath, `${procurementPath}/available-licenses`,
  ]));
  expect(view.text()).toContain(purposeFor(other));
  expectOnlyChecks(1);
});

it('核对返回 404 而原单仍可读时更新原单详情且不披露关联批次', async () => {
  const { api, check, rows, reopen, expectOnlyChecks } = fixture();
  const view = await reopen();
  expectPending(view);
  const callsBefore = api.mock.calls.length;
  check.mockImplementation(async () => {
    const detail = original(root, 1, true, false);
    const delivery = { ...detail.procurement_result, pending_verification: [] };
    rows.set(root, {
      ...detail,
      can_check_allocation: false,
      allocation_scope: { available: false, reason: 'approval_not_found' },
      procurement_result: delivery,
      business: { ...detail.business, delivery },
    });
    throw new ApiError('approval not found', 404, 'approval_not_found');
  });

  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.get(outcome).text()).toContain('已交付 1 / 3 席');
  expect(view.get(allocationStatus).find('button').exists()).toBe(false);
  expect(view.find(form).exists()).toBe(false);
  expect(view.get('[role="alert"]').text()).toBe('approval not found');
  expect(view.html()).not.toContain(pendingRecipient.batch_request_id);
  expect(view.get(outcome).text()).not.toContain(pendingRecipient.display_name);
  expect(api.mock.calls.slice(callsBefore).map(([url]) => url)).toEqual(expect.arrayContaining([
    detailPath(root), `${procurementPath}/capabilities`,
  ]));
  expectOnlyChecks(1);
});

it('核对和详情拒绝时独立清除详情，即使辅助读取失败', async () => {
  const { api, check, reopen, detailErrors, readErrors, expectOnlyChecks } = fixture();
  const view = await reopen();
  check.mockImplementation(async () => {
    for (const route of ['people', 'requests', 'available-licenses']) {
      readErrors.set(`${procurementPath}/${route}`, new ApiError('unavailable', 503));
    }
    detailErrors.set(root, new ApiError('detail forbidden', 403));
    throw new ApiError('check forbidden', 403);
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.find(outcome).exists()).toBe(false);
  expect(view.find(form).exists()).toBe(false);
  expect(view.text()).not.toContain('小陈待核对');
  expect(view.get('[role="alert"]').text()).toBe('check forbidden');
  expect(api.mock.calls.filter(([url]) => url === detailPath(root))).toHaveLength(2);
  expectOnlyChecks(1);
});

it.each([
  ['核对返回 403 后的详情 GET', 403, 403],
  ['核对返回 403 后的详情 GET', 404, 403],
  ['核对返回 404 后的详情 GET', 404, 404],
  ['核对成功后的详情 GET', 403, 200],
  ['核对成功后的详情 GET', 404, 200],
] as const)('%s 返回 %s 时立即移除被拒申请，即使列表刷新返回 503', async (_, status, checkStatus) => {
  const verified = checkStatus === 200;
  const { api, check, rows, detailErrors, listRequests, reopen, expectOnlyChecks } = fixture();
  const view = await reopen();
  expect(view.text()).toContain(purposeFor(root));
  expect(view.text()).toContain(purposeFor(other));
  const callsBefore = api.mock.calls.length;

  // 正常刷新先读取列表再读详情；让第一次列表读取仍包含原单。
  if (verified) listRequests.mockResolvedValueOnce({ items: [...rows.values()] });
  let rejectListing!: (error: ApiError) => void;
  listRequests.mockImplementationOnce(() => new Promise((_, reject) => { rejectListing = reject; }));
  check.mockImplementation(async () => {
    detailErrors.set(root, new ApiError('detail no longer readable', status));
    if (!verified) throw new ApiError('check denied', checkStatus);
    return { ...original(root, 2), verification: { outcome: 'verified_delivered' } };
  });

  await checkButton(view).trigger('click');
  await flushPromises();
  const urls = api.mock.calls.slice(callsBefore).map(([url]) => url);
  expect(urls).toContain(detailPath(root));
  expect(urls.filter(url => url === requestsPath)).toHaveLength(verified ? 2 : 1);
  expect(rejectListing).toBeTypeOf('function');
  expect(view.find(outcome).exists()).toBe(false);
  expect(view.text()).not.toContain(purposeFor(root));
  expect(view.text()).toContain(purposeFor(other));

  rejectListing(new ApiError('listing unavailable', 503));
  await flushPromises();
  expect(view.find(outcome).exists()).toBe(false);
  expect(view.text()).not.toContain(purposeFor(root));
  expect(view.text()).toContain(purposeFor(other));
  expectOnlyChecks(1);
});

it('核对拒绝后列表 GET 返回 403 时清空整份列表，即使原单详情仍可读', async () => {
  const { api, check, reopen, readErrors, expectOnlyChecks } = fixture();
  const view = await reopen();
  expect(view.text()).toContain(purposeFor(root));
  expect(view.text()).toContain(purposeFor(other));
  const callsBefore = api.mock.calls.length;
  readErrors.set(requestsPath, new ApiError('listing forbidden', 403));
  check.mockRejectedValue(new ApiError('check forbidden', 403));

  await checkButton(view).trigger('click');
  await flushPromises();
  expect(api.mock.calls.slice(callsBefore).map(([url]) => url)).toContain(requestsPath);
  expect(view.text()).not.toContain(purposeFor(root));
  expect(view.text()).not.toContain(purposeFor(other));
  expectPending(view);
  expectOnlyChecks(1);
});

it('核对成功后辅助刷新失败仍保留结论和新详情', async () => {
  const { check, reopen, readErrors, expectOnlyChecks } = fixture();
  const view = await reopen();
  check.mockImplementation(async () => {
    readErrors.set(`${procurementPath}/people`, new ApiError('unavailable', 503));
    return { ...original(root, 2), verification: { outcome: 'verified_delivered' } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.get(outcome).text()).toContain('已交付 2 / 3 席');
  expect(view.text()).toContain('已核实交付成功');
  expect(view.text()).not.toContain('小陈待核对');
  expect(view.find('[role="alert"]').exists()).toBe(false);
  expectOnlyChecks(1);
});

it.each([['detail', 403], ['capabilities', 403], ['detail', 404]] as const)('核对成功后 %s 返回 %s 时清除详情', async (route, status) => {
  const { check, reopen, rows, detailErrors, readErrors, expectOnlyChecks } = fixture();
  const view = await reopen();
  check.mockImplementation(async () => {
    const latest = original(root, 2);
    rows.delete(root);
    if (route === 'detail') detailErrors.set(root, new ApiError('access revoked', status));
    else readErrors.set(`${procurementPath}/capabilities`, new ApiError('access revoked', status));
    return { ...latest, verification: { outcome: 'verified_delivered' } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.find(outcome).exists()).toBe(false);
  expect(view.find(form).exists()).toBe(false);
  expect(view.text()).not.toContain('已核实交付成功');
  expectOnlyChecks(1);
});

it.each(['verified_delivered', 'verified_not_committed'])('重开原单显示持久核对结果 %s', async (result) => {
  const { rows, reopen, expectOnlyChecks } = fixture();
  const latest = original(root, result === 'verified_delivered' ? 2 : 1);
  Object.assign(latest.procurement_result, { allocation_verifications: [{ ...pendingRecipient, outcome: result }] });
  rows.set(root, latest);
  const view = await reopen();
  expect(view.get('[aria-label="核对结果"]').text()).toContain(result === 'verified_delivered' ? '小陈 · 核实成功' : '小陈 · 核实未成功');
  expectOnlyChecks(0);
});

it('核对权限被拒绝但详情仍可读时保留当前详情', async () => {
  const capabilities = { can_create: true, can_reconcile: true, can_authorize_recovery: true };
  const { check, rows, reopen, expectOnlyChecks } = fixture('security', capabilities);
  const view = await reopen();
  check.mockImplementation(async () => {
    capabilities.can_authorize_recovery = false;
    rows.get(root)!.can_check_allocation = false;
    throw new ApiError('check forbidden', 403);
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expectPending(view);
  expect(view.get(allocationStatus).find('button').exists()).toBe(false);
  expect(view.get('[role="alert"]').text()).toBe('check forbidden');
  expectOnlyChecks(1);
});

it.each([403, 404])('核对返回 %s 时立即隐藏按钮，补读均返回 503 也要等详情重新授权', async status => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  const { api, check, reopen, expectOnlyChecks } = fixture();
  const view = await reopen();
  const callsBefore = api.mock.calls.length;
  let rejectReads!: (error: ApiError) => void;
  const pendingRead = new Promise<never>((_, reject) => { rejectReads = reject; });
  const message = status === 404 ? 'approval not found' : 'check forbidden';
  check.mockImplementation(async () => {
    api.mockImplementationOnce(() => pendingRead).mockImplementationOnce(() => pendingRead);
    throw new ApiError(message, status);
  });

  await checkButton(view).trigger('click');
  await flushPromises();
  expect(api.mock.calls.slice(callsBefore).map(([url]) => url)).toEqual([
    checkPath, detailPath(root), `${procurementPath}/capabilities`,
    `${detailPath(root)}/events?after=0&limit=200`,
  ]);
  expectPending(view);
  expect(view.get(allocationStatus).find('button').exists()).toBe(false);

  rejectReads(new ApiError('read unavailable', 503));
  await flushPromises();
  expectPending(view);
  expect(view.get(allocationStatus).find('button').exists()).toBe(false);
  expect(view.get('[role="alert"]').text()).toBe(message);

  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(checkButton(view).attributes('disabled')).toBeUndefined();
  expectOnlyChecks(1);
});

it('轮询许可拒绝只清除复用选项，保留详情与轮询', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  const { availableLicenses, reopen, expectOnlyChecks } = fixture();
  availableLicenses.mockReturnValue([{ order_id: order, item_id: itemId, available: 1 }]);
  const view = await reopen();
  await view.get('[aria-label="商品"]').setValue(itemId);
  const reuseOption = () => view.findAll(`option[value="${order}"]`).some(option => option.text().includes('复用'));
  expect(reuseOption()).toBe(true);
  availableLicenses.mockImplementationOnce(() => { throw new ApiError('licenses forbidden', 403); });
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(reuseOption()).toBe(false);
  expectPending(view);
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(reuseOption()).toBe(true);
  expect(availableLicenses).toHaveBeenCalledTimes(3);
  expectPending(view);
  expectOnlyChecks(0);
});

it('轮询更新复用下拉框中的空闲席位，不需要重新加载页面', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  const { availableLicenses, reopen, expectOnlyChecks } = fixture();
  availableLicenses.mockReturnValue([{ order_id: order, item_id: itemId, available: 1 }]);
  const view = await reopen();
  await view.get('[aria-label="商品"]').setValue(itemId);
  const option = () => view.get(`option[value="${order}"]`).text();
  expect(option()).toContain('空闲 1');
  availableLicenses.mockReturnValue([{ order_id: order, item_id: itemId, available: 2 }]);
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(option()).toContain('空闲 2');
  expect(availableLicenses).toHaveBeenCalledTimes(2);
  expectOnlyChecks(0);
});

function findRefundForm(view: View) {
  return view.findAll('form').find(candidate =>
    candidate.findAll('h3').some(heading => heading.text() === '按原付款申请退款'),
  );
}

it('已付款原单待核对时隐藏退款申请，核对清除待核对席位后恢复', async () => {
  const { check, rows, reopen, expectOnlyChecks } = fixture();
  const view = await reopen();
  expect(findRefundForm(view)).toBeUndefined();
  check.mockImplementation(async () => {
    const detail = original(root, 1);
    rows.set(root, detail);
    return { ...detail, verification: { outcome: 'verified_not_committed' } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(findRefundForm(view)?.get(`option[value="${order}"]`).exists()).toBe(true);
  expectOnlyChecks(1);
});

it('退款入口和订单选择随轮询返回的可退款订单更新', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  const { rows, reopen, expectOnlyChecks } = fixture();
  const row = original(root, 1);
  const delivery = { ...row.procurement_result, pending_verification: [] };
  const detail = { ...row, procurement_result: delivery, business: { ...row.business, delivery } };
  rows.set(root, { ...detail, refundable_orders: [] });
  const view = await reopen();
  expect(view.get(outcome).text()).toContain('已交付 1 / 3 席');
  expect(findRefundForm(view)).toBeUndefined();

  rows.set(root, { ...detail, refundable_orders: [order] });
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  const orderSelect = () => findRefundForm(view)!.get<HTMLSelectElement>('select').element;
  expect(Array.from(orderSelect().options, option => option.value)).toEqual([order]);
  expect(orderSelect().value).toBe(order);

  const otherOrder = 'another-paid-order';
  rows.set(root, {
    ...detail,
    procurement_result: { ...delivery, orders: [order, otherOrder] },
    refundable_orders: [otherOrder],
  });
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(Array.from(orderSelect().options, option => option.value)).toEqual([otherOrder]);
  expect(orderSelect().value).toBe(otherOrder);
  expectOnlyChecks(0);
});

it('独立单一订单复用核实未成功后恢复修改并重新报价入口', async () => {
  const { check, rows, reopen, expectOnlyChecks } = fixture();
  const detail = {
    ...original(root, 0),
    snapshot: { procurement: {
      purpose: '研发', quotes: [], reused_licenses: [{ order_id: order, item_id: itemId, quantity: 1 }],
    } },
    allocation_scope: { available: false, reason: 'procurement_allocation_unique_order_required' },
    can_revise: true,
  };
  rows.set(root, { ...original(root, 0, true), snapshot: detail.snapshot, can_revise: false });
  const view = await reopen();
  check.mockImplementation(async () => {
    rows.set(root, detail);
    return { ...detail, verification: { outcome: 'verified_not_committed' } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();

  expect(view.get('.notice').text()).toBe('已核实本次分配未成功，已恢复修改并重新报价入口。');
  const status = view.get(allocationStatus).text();
  expect(status).toBe('当前不开放分批分配入口，可通过下方“修改并重新报价”继续办理。');
  expect(status).not.toContain('暂不可分配，仅供核对');
  expect(view.find(form).exists()).toBe(false);
  const button = reviseButton(view);
  expect(button).toBeDefined();
  await button!.trigger('click');
  expect(view.get('form h2').text()).toBe('重新报价与确认');
  expect(view.get<HTMLSelectElement>('[aria-label="商品"]').element.value).toBe(itemId);
  expect(view.get<HTMLInputElement>('[aria-label="数量"]').element.value).toBe('1');
  expectOnlyChecks(1);
});

it.each([false, true])('原订单席位不足时不提示通过修订续办分配（核对后=%s）', async afterCheck => {
  const { check, rows, reopen, expectOnlyChecks } = fixture();
  const detail = {
    ...original(root, 1),
    allocation_scope: { available: false, reason: 'procurement_reuse_license_capacity_changed' },
    can_revise: true,
  };
  if (!afterCheck) rows.set(root, detail);
  const view = await reopen();
  if (afterCheck) {
    check.mockImplementation(async () => {
      rows.set(root, detail);
      return { ...detail, verification: { outcome: 'verified_not_committed' } };
    });
    await checkButton(view).trigger('click');
    await flushPromises();
    expect(view.get('.notice').text()).toBe('已核实本次分配未成功，原单不满足续办条件，仅保留只读核对结果。');
  }

  const status = view.get(allocationStatus).text();
  expect(status).toContain('暂不可分配，仅供核对。');
  expect(status).toContain('原订单剩余席位不足。');
  expect(status).not.toContain('当前不开放分批分配入口，可通过下方“修改并重新报价”继续办理。');
  expect(view.find(form).exists()).toBe(false);
  expect(reviseButton(view)?.attributes('disabled')).toBeUndefined();
  expect(reviseButton(view)).toBeDefined();
  expectOnlyChecks(Number(afterCheck));
});

it.each([false, true])('核对时无创建权限或刷新发现撤权（初始有权限=%s）仅显示只读结果', async canCreate => {
  const capabilities = { can_create: canCreate };
  const { check, rows, reopen, expectOnlyChecks } = fixture('hr', capabilities);
  const view = await reopen();
  check.mockImplementation(async () => {
    capabilities.can_create = false;
    const detail = {
      ...original(root, 1),
      allocation_scope: { available: false, reason: 'procurement_allocation_unique_order_required' },
      can_revise: true,
    };
    rows.set(root, detail);
    return { ...detail, verification: { outcome: 'verified_not_committed' } };
  });

  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.get('[role="status"].notice').text()).toBe('已核实本次分配未成功，原单不满足续办条件，仅保留只读核对结果。');
  expect(reviseButton(view)).toBeUndefined();
  expect(view.find(form).exists()).toBe(false);
  expectOnlyChecks(1);
});

it.each([
  ['多订单', 'procurement_allocation_unique_order_required', [order, 'second-order']],
  ['交付异常', 'procurement_retained_effect_changed', [order]],
] as const)('%s原单核实未成功后仅保留只读核对结果', async (_, reason, orders) => {
  const { check, rows, reopen, expectOnlyChecks } = fixture();
  const pending = original(root, 1, true);
  pending.procurement_result.orders = [...orders];
  rows.set(root, { ...pending, can_revise: false });
  const view = await reopen();
  check.mockImplementation(async () => {
    const latest = original(root, 1, false, false);
    latest.procurement_result.orders = [...orders];
    const detail = { ...latest, allocation_scope: { available: false, reason }, can_revise: false };
    rows.set(root, detail);
    return { ...detail, verification: { outcome: 'verified_not_committed' } };
  });
  await checkButton(view).trigger('click');
  await flushPromises();
  expect(view.get('.notice').text()).toBe('已核实本次分配未成功，原单不满足续办条件，仅保留只读核对结果。');
  expect(view.get(allocationStatus).text()).toContain('暂不可分配，仅供核对');
  expect(reviseButton(view)).toBeUndefined();
  expect(view.find(form).exists()).toBe(false);
  expectOnlyChecks(1);
});

it('核对在途时切换申请，迟到的结果和提示不覆盖当前详情', async () => {
  const { api, check, open, reopen, expectOnlyChecks } = fixture();
  let resolve!: (result: unknown) => void;
  check.mockImplementation(() => new Promise(done => { resolve = done; }));
  const view = await reopen();
  await checkButton(view).trigger('click');
  expect(checkButton(view).attributes('disabled')).toBeDefined();
  await open(view, other);
  expect(view.get(outcome).text()).toContain('已交付 0 / 3 席');
  const callsBefore = api.mock.calls.length;
  resolve({ ...original(root, 2), verification: { outcome: 'verified_delivered' } });
  await flushPromises();
  expect(view.get(outcome).text()).toContain('已交付 0 / 3 席');
  expect(view.text()).not.toContain('已核实交付成功');
  expect(api.mock.calls).toHaveLength(callsBefore);
  expectOnlyChecks(1);
});
