// Drive the real UI, observe only allowlisted network metadata, and synchronize
// with the real worker at the points where execution changes the purchase.
import { createRequire } from 'node:module';
import { readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const { chromium, expect } = createRequire(new URL('../apps/web/package.json', import.meta.url))('@playwright/test');
const { origin, output } = JSON.parse(process.env.CASEFLOW_T16_BROWSER);
const absent = ['DATABASE_URL', 'REDIS_URL', 'AUTH_CREDENTIALS', 'EXECUTION_ENCRYPTION_KEY',
  'PROVIDER_GRANT_SECRET', 'MOCKCORP_PROVIDER_GRANT_SECRET', 'OPENAI_API_KEY', 'LANGFUSE_SECRET_KEY']
  .every(key => !Object.hasOwn(process.env, key));
if (!absent || !/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw Error('Invalid Edge test environment');

const listingPath = '/v1/procurement/requests';
const conversationsPath = '/v1/assistant/conversations';
const reason = '第三席超时未核实，经核对按当前结果人工结案';
const todoLabel = '采购进度与待办';
const reviewLabel = '核对保留效果与原补正流程';
const detailPath = id => `/v1/approval-requests/${id}`;
const file = name => path.join(output, name);
const report = { result: 'failed', calls: [], checks: {}, errors: [] };
const panel = page => page.locator('.procurement-panel');
const delivery = page => panel(page).getByRole('region', { name: '真实采购交付' });
const todos = page => panel(page).getByRole('heading', { name: todoLabel, exact: true })
  .locator('xpath=following-sibling::ul[1]').getByRole('button');
const closure = page => panel(page).getByRole('form', { name: '人工结案' });
const button = (scope, name) => scope.getByRole('button', { name, exact: true });
const response = (page, method, endpoint) => page.waitForResponse(r =>
  r.request().method() === method && new URL(r.url()).pathname === endpoint);
const save = () => writeFile(file('network-and-result.json'), JSON.stringify(report, null, 2));
const writesSince = start => report.calls.slice(start).filter(row => !['GET', 'HEAD', 'OPTIONS'].includes(row.method));

let browser;
async function barrier(name, value = {}) {
  await save();
  await writeFile(file(`${name}.new`), JSON.stringify(value));
  await rename(file(`${name}.new`), file(`${name}.json`));
  const deadline = Date.now() + 65_000;
  while (Date.now() < deadline) {
    try { return JSON.parse(await readFile(file(`${name}-verified.json`), 'utf8')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    await sleep(100);
  }
  throw Error(`Worker barrier timeout: ${name}`);
}

async function tab(actor) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  page.setDefaultTimeout(15_000);
  const observed = new WeakMap();
  page.on('pageerror', () => report.errors.push({ stage: report.stage, name: 'PageError' }));
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.origin !== origin || !url.pathname.startsWith('/v1/')) return;
    const row = { actor, path: url.pathname, method: request.method(), status: null };
    observed.set(request, row);
    report.calls.push(row);
  });
  page.on('response', result => {
    const row = observed.get(result.request());
    if (row) row.status = result.status();
  });
  return page;
}

async function login(page, actor) {
  await page.locator('#credential').fill(actor);
  await button(page, '进入工作台').click();
}

async function loadWorkspace(page, actor, reload = false) {
  if (reload) {
    // A hash-only route change does not clear the current page's in-memory login.
    await page.goto(`${origin}/approvals#procurement`);
    await page.reload();
  } else {
    await page.goto(`${origin}/approvals#procurement`);
  }
  const listing = response(page, 'GET', listingPath);
  await login(page, actor);
  const result = await listing;
  expect(result.status()).toBe(200);
  const { items } = await result.json();
  const active = items.filter(row => !row.manually_closed && !row.manual_closure);
  await expect(todos(page)).toHaveCount(active.length);
  return { items, active };
}

async function openActive(page, actor, id, reload = false) {
  const { active } = await loadWorkspace(page, actor, reload);
  const index = active.findIndex(row => row.id === id);
  expect(index, 'requested item belongs to the active list').toBeGreaterThanOrEqual(0);
  const opened = response(page, 'GET', detailPath(id));
  await todos(page).nth(index).click();
  expect((await opened).status()).toBe(200);
  await expect(panel(page).getByRole('heading', { name: `申请 ${id}`, exact: true })).toBeVisible();
  return { row: await (await opened).json(), active };
}

async function approve(page, id, reload) {
  await openActive(page, 'lead', id, reload);
  const detail = panel(page).locator('article.notice');
  await detail.getByLabel('审批理由', { exact: true }).fill('已核对原订单与本批席位');
  for (let i = 0; i < 10; i++) {
    const decided = response(page, 'POST', `${detailPath(id)}/decision`);
    await button(detail, '批准当前关口').click();
    const result = await decided;
    if (result.status() === 409 && (await result.json()).detail === 'approval_busy_retry') {
      await sleep(400);
      continue;
    }
    expect(result.status()).toBe(200);
    return;
  }
  throw Error('Approval remained busy');
}

async function createOriginal(page, lead) {
  await page.goto(`${origin}/approvals#/assistant`);
  const capabilities = response(page, 'GET', '/v1/workspace/capabilities');
  await login(page, 'hr');
  expect((await capabilities).status()).toBe(200);
  const intake = response(page, 'POST', '/v1/assistant/procurement-intake');
  await page.getByRole('textbox', { name: /采购咨询或办理|直接说要办的事/ })
    .fill('请现在先买 3 席 ci-seat 用于研发构建，人员下周再定，本次预算最多 200 元。');
  await button(page, '发送').click();
  expect((await intake).status()).toBe(200);
  const draft = page.getByRole('region', { name: '已保存采购草稿' });
  await expect(draft).toContainText(/ci-seat\s+3\s+席.*待指定\s+3\s+人/);
  const session = new URL(page.url()).hash.split('/').at(-1);
  expect(/^[\w-]+$/.test(session)).toBe(true);
  const workspaceApi = `${conversationsPath}/${session}/procurement-workspace`;
  const hydrated = response(page, 'GET', workspaceApi);
  await button(draft, '去采购工作台').click();
  const intent = { assignment_intent: 'buy_then_assign', lines: [{ item_id: 'ci-seat', quantity: 3, assignee_ids: [] }] };
  expect((await hydrated).status()).toBe(200);
  expect(await (await hydrated).json()).toMatchObject({ draft: intent, request_ref: null });
  await expect(panel(page).getByRole('region', { name: '对话采购草稿' })).toContainText('先买后分配');
  const quote = response(page, 'POST', `${workspaceApi}/quote`);
  await button(panel(page), '获取可信报价').click();
  expect((await quote).status()).toBe(200);
  expect((await (await quote).json()).total_cents).toBe(16500);
  const submitted = response(page, 'POST', `${workspaceApi}/submit`);
  await button(panel(page), '确认报价并提交').click();
  const result = await submitted;
  expect(result.status()).toBe(200);
  expect(result.request().postDataJSON().draft).toMatchObject(intent);
  const root = (await result.json()).request_ref.id;
  report.original = root;
  report.session = session;
  await approve(lead, root, false);
  const { order } = await barrier('original-approved', { root, session });
  report.order = order;
  report.checks.purchase = { assignment_intent: 'buy_then_assign', expected_seats: 3, total_cents: 16500 };
  return { root, order, session };
}

async function allocate(page, lead, root, order, person, index) {
  const { row } = await openActive(page, 'hr', root, true);
  expect(row.allocation_scope).toMatchObject({ available: true, order_id: order });
  expect(row.procurement_result.delivered_seats).toBe(index - 1);
  const form = panel(page).getByRole('form', { name: '分配已付席位' });
  const select = form.getByLabel('本批接收人');
  await select.selectOption([person]);
  const reviewed = response(page, 'POST', `${listingPath}/${root}/allocation-preview`);
  await button(form, '核对本批分配').click();
  expect((await reviewed).status()).toBe(200);
  expect(await (await reviewed).json()).toMatchObject({
    paid_cents: 16500, remaining_payable_cents: 0,
    reused_licenses: [{ order_id: order, item_id: 'ci-seat', quantity: 1, assignee_ids: [person] }],
  });
  const submitted = response(page, 'POST', `${listingPath}/${root}/revise`);
  await button(form, '确认并提交本批审批').click();
  expect((await submitted).status()).toBe(200);
  const batch = (await (await submitted).json()).id;
  await approve(lead, batch, true);
  await barrier(`batch-${index}-approved`, { id: batch });
  return batch;
}

async function loadAssistant(page, session, root, reload = false) {
  if (reload) await page.reload();
  else await page.goto(`${origin}/approvals#/assistant/${session}`);
  const unfinished = response(page, 'GET', `${conversationsPath}/${session}/unfinished`);
  const followup = response(page, 'GET', `${conversationsPath}/${session}/followup/approval/${root}`);
  await login(page, 'hr');
  const [unfinishedResult, feedResult] = await Promise.all([unfinished, followup]);
  expect(unfinishedResult.status()).toBe(200);
  expect(feedResult.status()).toBe(200);
  const [work, feed] = await Promise.all([unfinishedResult.json(), feedResult.json()]);
  const section = page.getByRole('region', { name: '提交后跟进' }).filter({ hasText: root });
  return { section, feed, unfinished: work.items };
}

async function shots(page, target, name, mask) {
  for (const [size, width, height] of [['desktop', 1440, 1080], ['mobile', 390, 844]]) {
    await page.setViewportSize({ width, height });
    await expect(target).toBeVisible();
    await target.screenshot({ path: file(`${name}-${size}.png`), mask });
  }
  await page.setViewportSize({ width: 1440, height: 1080 });
}

function shape(data) {
  return data.seats.map(row => ({ person_id: row.person_id, status: row.status }))
    .sort((a, b) => a.person_id.localeCompare(b.person_id));
}

try {
  browser = await chromium.launch({
    channel: 'msedge', headless: true, args: ['--disable-background-networking'],
    env: Object.fromEntries(Object.entries(process.env).filter(([key]) => key !== 'CASEFLOW_T16_BROWSER')),
  });
  report.browser = { channel: 'msedge', version: browser.version() };
  const hr = await tab('hr'), lead = await tab('lead'), security = await tab('security'), assistant = await tab('hr');
  report.stage = 'purchase';
  const { root, order, session } = await createOriginal(hr, lead);
  const batches = [];
  for (const [index, person] of ['emp', 'lead', 'peer'].entries()) {
    report.stage = `allocate-${index + 1}`;
    batches.push(await allocate(hr, lead, root, order, person, index + 1));
  }
  report.batches = batches;
  report.stage = 'pending-before-closure';
  const closedFamily = new Set([root, ...batches]);
  const { row: pending, active: pendingRows } = await openActive(hr, 'hr', root, true);
  expect(pendingRows.some(row => row.id === batches[2] && row.status === 'blocked')).toBe(true);
  const remainingRows = pendingRows.filter(row => !closedFamily.has(row.id));
  const remainingLabels = (await todos(hr).allTextContents())
    .filter((_, index) => !closedFamily.has(pendingRows[index].id)).map(label => label.trim());
  const procurement = pending.procurement_result;
  expect([procurement.delivered_seats, procurement.expected_seats, procurement.pending_verification_seats, procurement.pending_seats]).toEqual([2, 3, 1, 0]);
  expect(procurement.deliveries.map(row => row.person_id).sort()).toEqual(['emp', 'lead']);
  expect(procurement.pending_verification.map(row => [row.person_id, row.batch_request_id])).toEqual([['peer', batches[2]]]);
  await expect(closure(hr)).toHaveCount(0);
  await expect(delivery(hr)).toContainText(/已交付\s+2\s*\/\s*3\s+席\s*·\s*待核对 1 席/);
  await expect(delivery(hr).getByRole('list', { name: '待核对接收人' })).toContainText('小陈待核对 1 席');
  const before = await loadAssistant(assistant, session, root);
  expect(before.feed.facts.progress.state).toBe('partial');
  expect(before.feed.actions.map(action => action.id)).toContain('review_remaining');
  expect(before.unfinished.map(row => row.request_ref.id)).toContain(batches[2]);
  await expect(button(before.section, reviewLabel)).toBeVisible();
  await expect(assistant.getByRole('article', { name: '未办完申请' })).toBeVisible();
  await shots(hr, delivery(hr), 'pending-delivery', [delivery(hr).locator('ul')]);
  report.checks.pending = { delivered_seats: 2, expected_seats: 3, pending_verification_seats: 1, review_remaining: true };
  await barrier('pending-observed');

  report.stage = 'manual-close';
  const { row: open } = await openActive(security, 'security', root);
  expect(open.can_manual_close).toBe(true);
  const form = closure(security);
  await expect(button(form, '确认人工结案')).toBeDisabled();
  await form.getByLabel('结案原因', { exact: true }).fill(reason);
  const start = report.calls.length;
  const endpoint = `${listingPath}/${root}/manual-close`;
  const submitted = response(security, 'POST', endpoint);
  await button(form, '确认人工结案').click();
  const result = await submitted;
  expect(result.status()).toBe(200);
  expect(result.request().postDataJSON().reason === reason).toBe(true);
  expect(Boolean(result.request().headers()['idempotency-key'])).toBe(true);
  const saved = (await result.json()).manual_closure;
  expect(saved.reason === reason).toBe(true);
  expect(saved.actor).toBe('security');
  expect(Boolean(saved.closed_at)).toBe(true);
  await expect(delivery(security).getByRole('heading', { name: '已人工结案', exact: true })).toBeVisible();
  expect(writesSince(start)).toEqual([{ actor: 'security', path: endpoint, method: 'POST', status: 200 }]);

  report.stage = 'refresh-assistant-and-workspace';
  const reloadStart = report.calls.length;
  const refreshed = await loadAssistant(assistant, session, root, true);
  expect(refreshed.feed.facts.progress.state).toBe('manually_closed');
  expect(refreshed.feed.facts.remaining).toBeNull();
  expect(refreshed.feed.actions.map(action => action.id)).toEqual(['open_request']);
  expect(refreshed.unfinished).toHaveLength(0);
  await expect(refreshed.section.getByRole('status').filter({ hasText: '已人工结案' })).toBeVisible();
  await expect(button(refreshed.section, '进入原办理流程核对')).toBeVisible();
  await expect(button(refreshed.section, reviewLabel)).toHaveCount(0);
  await expect(assistant.getByRole('article', { name: '未办完申请' })).toHaveCount(0);
  await shots(assistant, refreshed.section.getByRole('status').filter({ hasText: '已人工结案' }), 'assistant-closed', []);

  const workspace = await loadWorkspace(hr, 'hr', true);
  expect(workspace.active.map(row => row.id)).toEqual(remainingRows.map(row => row.id));
  expect(workspace.items.some(row => row.id === root && Boolean(row.manual_closure))).toBe(true);
  const blockedBatch = workspace.items.find(row => row.id === batches[2]);
  expect(blockedBatch?.manually_closed).toBe(true);
  expect(Object.hasOwn(blockedBatch, 'manual_closure')).toBe(false);
  const activeLabelsMatch = JSON.stringify((await todos(hr).allTextContents()).map(label => label.trim())) === JSON.stringify(remainingLabels);
  expect(activeLabelsMatch, 'active list DOM contains exactly the previously active rows, minus the closed family').toBe(true);
  const history = panel(hr).getByRole('region', { name: '已结案历史' });
  await expect(button(history, root)).toBeVisible();
  await expect(history.getByRole('button')).toHaveCount(1);
  await expect(button(history, batches[2])).toHaveCount(0);
  report.checks.refreshed = {
    workspace_todo: false, closed_family_todo: false, history_request_ids: [root],
    blocked_batch: { id: batches[2], manually_closed: true, has_manual_closure: false },
    assistant_unfinished: 0, followup_state: 'manually_closed', followup_actions: ['open_request'],
  };

  report.stage = 'reopen-by-original-number';
  const detail = response(hr, 'GET', detailPath(root));
  await button(history, root).click();
  expect((await detail).status()).toBe(200);
  const reopened = await (await detail).json();
  expect(reopened.id).toBe(root);
  const closed = reopened.manual_closure;
  expect(closed.reason === reason).toBe(true);
  expect(closed.closed_at === saved.closed_at).toBe(true);
  expect([closed.delivered_seats, closed.expected_seats, closed.unverified_seats]).toEqual([2, 3, 1]);
  expect(closed.orders).toEqual([order]);
  expect(shape(closed)).toEqual([
    { person_id: 'emp', status: 'delivered' }, { person_id: 'lead', status: 'delivered' },
    { person_id: 'peer', status: 'unverified_at_closure' },
  ]);
  expect([reopened.procurement_result.delivered_seats, reopened.procurement_result.expected_seats]).toEqual([2, 3]);
  expect(reopened.procurement_result.status).not.toBe('delivered');
  await expect(panel(hr).getByRole('heading', { name: `申请 ${root}`, exact: true })).toBeVisible();
  const final = delivery(hr);
  await expect(final.getByRole('heading', { name: '已人工结案', exact: true })).toBeVisible();
  const reasonText = final.getByText(`结案原因：${reason}`, { exact: true });
  await expect(reasonText).toBeVisible();
  await expect(final).toContainText(/已交付\s+2\s*\/\s*3\s+席\s*·\s*结案时未核实 1 席/);
  await expect(final).not.toContainText(/3\s*\/\s*3|已全部交付|已按回执完成交付/);
  const seats = final.getByRole('list', { name: '结案席位' });
  await expect(seats.getByRole('listitem')).toHaveCount(3);
  await expect(seats.getByRole('listitem').filter({ hasText: /·\s*已交付\s*·/ })).toHaveCount(2);
  await expect(seats.getByRole('listitem').filter({ hasText: /小陈\s*·\s*结案时未核实/ })).toHaveCount(1);
  await expect(button(panel(hr), '查看核对结果')).toHaveCount(0);
  await expect(closure(hr)).toHaveCount(0);
  await shots(hr, final, 'reopened-closure', [reasonText, seats]);
  expect(writesSince(reloadStart)).toEqual([]);
  report.checks.reopened = { reason_matches: true, delivered_seats: 2, expected_seats: 3, unverified_seats: 1, seats: shape(closed), writes: 0 };
  expect(report.errors).toEqual([]);
  report.result = 'passed';
  console.log(`Edge ${report.browser.version}: manual closure 2/3; original ${root}`);
} catch (error) {
  // Never include arbitrary exception content, response bodies, or DOM content in logs.
  const check = error instanceof Error ? error.message.match(/^expect\([^)]*\)\.[A-Za-z]+|^Timeout\s+\d+ms/)?.[0] : null;
  const source = error instanceof Error ? [...(error.stack || '').matchAll(/t16_manual_closure_browser\.mjs:(\d+):(\d+)/g)]
    .map(match => `t16_manual_closure_browser.mjs:${match[1]}:${match[2]}`) : [];
  report.error = { stage: report.stage, check: check || 'Browser assertion or operation failed', source };
  console.error(JSON.stringify(report.error));
  process.exitCode = 1;
} finally {
  await browser?.close();
  await save();
}
