// Real Edge traffic is observed, never routed or replaced. The Python runner
// parks only the supplier-side bind and checks database effects at the barriers.
import { createRequire } from 'node:module';
import { readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const { chromium, expect } = createRequire(path.resolve('apps/web/package.json'))('@playwright/test');
const secretEnvAbsent = [
  'DATABASE_URL', 'REDIS_URL', 'EXECUTION_ENCRYPTION_KEY', 'PROVIDER_GRANT_SECRET',
  'MOCKCORP_PROVIDER_GRANT_SECRET', 'AUTH_CREDENTIALS', 'OPENAI_API_KEY', 'LANGFUSE_SECRET_KEY',
].every(key => !Object.hasOwn(process.env, key));
expect(secretEnvAbsent, 'browser process must not inherit server secrets').toBe(true);
const { origin, output, committed } = JSON.parse(process.env.CASEFLOW_T15_BROWSER);
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw Error('Loopback only');
const listingPath = '/v1/procurement/requests';
let root, order, originalPath, checkPath;
const detailPath = id => `/v1/approval-requests/${id}`;
const file = name => path.join(output, name);
const report = { result: 'failed', calls: [], checks: {}, errors: [] };
const save = () => writeFile(file('network-and-result.json'), JSON.stringify(report, null, 2));
const panel = page => page.locator('.procurement-panel');
const button = (scope, name) => scope.getByRole('button', { name, exact: true });
const allocation = page => panel(page).getByRole('form', { name: '分配已付席位' });
const allocationStatus = page => panel(page).getByRole('region', { name: '分配状态' });
const delivery = page => panel(page).getByRole('region', { name: '真实采购交付' });
const response = (page, method, endpoint) => page.waitForResponse(r =>
  r.request().method() === method && new URL(r.url()).pathname === endpoint);
const responseStatus = r => `${r.status()} ${new URL(r.url()).pathname}`;
let browser;

async function barrier(name, value = {}) {
  await save();
  await writeFile(file(`${name}.new`), JSON.stringify(value));
  await rename(file(`${name}.new`), file(`${name}.json`));
  const until = Date.now() + 80_000;
  while (Date.now() < until) {
    try { return JSON.parse(await readFile(file(`${name}-verified.json`), 'utf8')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    await sleep(100);
  }
  throw Error(`No worker verification: ${name}`);
}

async function tab(actor) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  page.setDefaultTimeout(12_000);
  const calls = new WeakMap();
  page.on('pageerror', () => report.errors.push({ stage: report.stage, name: 'PageError' }));
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.origin !== origin || !url.pathname.startsWith('/v1/')) return;
    const record = { actor, path: url.pathname, method: request.method(), status: null };
    calls.set(request, record);
    report.calls.push(record);
  });
  page.on('response', r => {
    const record = calls.get(r.request());
    if (record) record.status = r.status();
  });
  return page;
}

async function open(page, actor, id, reload = false) {
  if (reload) await page.reload();
  else await page.goto(`${origin}/approvals#procurement`);
  await page.locator('#credential').fill(actor);
  const listed = response(page, 'GET', listingPath);
  await button(page, '进入工作台').click();
  const list = await listed;
  expect(list.status()).toBe(200);
  const { items } = await list.json();
  const index = items.findIndex(row => row.id === id);
  expect(index, `request ${id} is listed for ${actor}`).toBeGreaterThanOrEqual(0);
  const rows = panel(page).getByRole('heading', { name: '采购进度与待办', exact: true })
    .locator('xpath=following-sibling::ul[1]').getByRole('button');
  await expect(rows).toHaveCount(items.length);
  const opened = response(page, 'GET', detailPath(id));
  await rows.nth(index).click();
  const detail = await opened;
  expect(detail.status()).toBe(200);
  await expect(panel(page).getByRole('heading', { name: `申请 ${id}`, exact: true })).toBeVisible();
  return detail.json();
}

async function createOriginal(page, lead) {
  await page.goto(`${origin}/approvals#/assistant`);
  await page.locator('#credential').fill('hr');
  const capabilities = response(page, 'GET', '/v1/workspace/capabilities');
  await button(page, '进入工作台').click();
  expect((await capabilities).status()).toBe(200);
  const intake = response(page, 'POST', '/v1/assistant/procurement-intake');
  await page.getByRole('textbox', { name: /采购咨询或办理|直接说要办的事/ }).fill('请现在先买 3 席 ci-seat 用于研发构建，人员下周再定，本次预算最多 200 元。');
  await button(page, '发送').click();
  expect((await intake).status()).toBe(200);
  const draft = page.getByRole('region', { name: '已保存采购草稿' });
  await expect(draft).toContainText(/ci-seat\s+3\s+席.*待指定\s+3\s+人/);
  const session = new URL(page.url()).hash.split('/').at(-1);
  const api = `/v1/assistant/conversations/${session}/procurement-workspace`;
  const saved = response(page, 'GET', api);
  await button(draft, '去采购工作台').click();
  const intent = { assignment_intent: 'buy_then_assign', lines: [{ item_id: 'ci-seat', quantity: 3, assignee_ids: [] }] };
  expect(await (await saved).json()).toMatchObject({ request_ref: null, draft: intent });
  const workspace = panel(page).getByRole('region', { name: '对话采购草稿' });
  await expect(workspace).toContainText('先买后分配');
  await shots(page, 'assistant-workbench', workspace);
  const quote = response(page, 'POST', `${api}/quote`);
  await button(panel(page), '获取可信报价').click();
  expect((await (await quote).json()).total_cents).toBe(16500);
  const submission = response(page, 'POST', `${api}/submit`);
  await button(panel(page), '确认报价并提交').click();
  const submitted = await submission;
  expect(submitted.status()).toBe(200);
  expect(submitted.request().postDataJSON().draft).toMatchObject(intent);
  root = (await submitted.json()).request_ref.id;
  originalPath = `${listingPath}/${root}`;
  checkPath = `${originalPath}/allocation-check`;
  report.original = root;
  report.session = session;
  await barrier('original', { root, session });
  await approve(lead, root);
  const { order: paidOrder } = await barrier('original-approved');
  await page.goto(`${origin}/approvals#procurement`);
  const paid = await open(page, 'hr', root, true);
  expect(paid.procurement_result.status).toBe('purchased_unassigned');
  expect(paid.allocation_scope.available).toBe(true);
  order = paid.allocation_scope.order_id;
  expect(order).toBe(paidOrder);
  report.order = order;
  return api;
}

async function submitBatch(page, person) {
  const form = allocation(page);
  await expect(form).toContainText(order);
  const select = form.getByLabel('本批接收人');
  if (person === 'peer') await expect(select.locator('option[value="peer"]')).toContainText('小陈');
  await select.selectOption([person]);
  const preview = response(page, 'POST', `${originalPath}/allocation-preview`);
  await button(form, '核对本批分配').click();
  const reviewed = await preview;
  expect(reviewed.status(), responseStatus(reviewed)).toBe(200);
  const quote = await reviewed.json();
  expect(quote).toMatchObject({
    paid_cents: 16500, remaining_payable_cents: 0,
    reused_licenses: [{ order_id: order, item_id: 'ci-seat', quantity: 1, assignee_ids: [person] }],
  });
  await expect(form).toContainText('新增应付 ¥0.00');
  const submission = response(page, 'POST', `${originalPath}/revise`);
  await button(form, '确认并提交本批审批').click();
  const submitted = await submission;
  expect(submitted.status(), responseStatus(submitted)).toBe(200);
  expect(submitted.request().postDataJSON()).toEqual({
    ...reviewed.request().postDataJSON(), allocation_review: quote.allocation_review,
  });
  expect(submitted.request().headers()['idempotency-key']).toBeTruthy();
  return (await submitted.json()).id;
}

async function approve(page, id, reload = false) {
  await open(page, 'lead', id, reload);
  const detail = panel(page).locator('article');
  await detail.getByLabel('审批理由', { exact: true }).fill('已核对原订单及小陈的零应付席位');
  for (let attempt = 0; attempt < 10; attempt++) {
    const pending = response(page, 'POST', `${detailPath(id)}/decision`);
    await button(detail, '批准当前关口').click();
    const result = await pending;
    const body = await result.json();
    if (result.status() === 409 && body.detail === 'approval_busy_retry') {
      await sleep(400);
      continue;
    }
    expect(result.status(), responseStatus(result)).toBe(200);
    return;
  }
  throw Error('Approval remained busy');
}

async function shots(page, name, target) {
  for (const [size, width, height] of [['desktop', 1440, 1080], ['mobile', 390, 844]]) {
    await page.setViewportSize({ width, height });
    await target.scrollIntoViewIfNeeded();
    await expect(target).toBeInViewport();
    // Mask evidence pixels only; keep the live controls and business assertions intact.
    const mask = [
      page.locator('input:not([type="number"]):not([type="checkbox"]):not([type="radio"]), textarea, [contenteditable="true"]'),
      panel(page).getByRole('heading', { name: '采购进度与待办', exact: true }).locator('xpath=following-sibling::ul[1]').getByRole('button'),
      panel(page).getByRole('region', { name: '自然语言采购需求核对' }),
      panel(page).locator('p').filter({ hasText: /^用途\s|业务增量说明|退款补正：/ }),
      panel(page).locator('.business-summary h3, .business-summary .review-values dd, .correction-panel, [aria-label="业务时间线"] ol li span'),
      page.locator('select, [aria-label="待核对接收人"], [aria-label="核对结果"], [aria-label="分配已付席位"] select, [aria-label="采购申请"] select'),
      page.locator('[aria-label="真实采购交付"] ul, [aria-label="操作恢复"], [role="alert"]'),
      panel(page).locator('p').filter({ hasText: /备注|审批理由|退款理由|退回原因/ }),
    ];
    await page.screenshot({ path: file(`${name}-${size}.png`), fullPage: true, mask });
  }
  await page.setViewportSize({ width: 1440, height: 1080 });
}

async function pendingView(page) {
  const region = delivery(page);
  for (const text of ['已交付 1 / 3 席', '待核对 1 席', '待指定 1 席']) {
    await expect(region).toContainText(text);
  }
  await expect(region.getByRole('list', { name: '待核对接收人' }).getByRole('listitem')).toHaveText(/小陈待核对 1 席/);
  await expect(allocation(page)).toHaveCount(0);
  await expect(button(allocationStatus(page), '查看核对结果')).toBeVisible();
}

async function resolvedView(page, delivered) {
  await expect(delivery(page)).toContainText(`已交付 ${delivered} / 3 席`);
  await expect(delivery(page)).toContainText(`待交付 ${3 - delivered} 席`);
  await expect(delivery(page).getByRole('list', { name: '待核对接收人' })).toHaveCount(0);
  await expect(button(panel(page), '查看核对结果')).toHaveCount(0);
  await expect(allocation(page)).toBeVisible();
  await expect(allocation(page)).toContainText(`待交付 ${3 - delivered} 席`);
}

const writesSince = start => report.calls.slice(start).filter(r => !['GET', 'HEAD', 'OPTIONS'].includes(r.method));

try {
  browser = await chromium.launch({
    channel: 'msedge',
    headless: true,
    args: ['--disable-background-networking'],
    env: Object.fromEntries(Object.entries(process.env).filter(([k]) => k !== 'CASEFLOW_T15_BROWSER')),
  });
  report.browser = { channel: 'msedge', version: browser.version() };
  const hr = await tab('hr'), lead = await tab('lead');
  report.stage = 'assistant-to-workbench';
  const workspaceApi = await createOriginal(hr, lead);
  await resolvedView(hr, 0);
  await shots(hr, 'paid', allocation(hr));
  report.stage = 'deliver-first-seat';
  const first = await submitBatch(hr, 'emp');
  report.first = first;
  await barrier('first-submitted', { id: first });
  await approve(lead, first, true);
  await barrier('first-approved');
  report.stage = 'submit-and-approve';
  const seeded = await open(hr, 'hr', root, true);
  expect(seeded.procurement_result.deliveries.map(row => row.person_id)).toEqual(['emp']);
  await resolvedView(hr, 1);
  const batch = await submitBatch(hr, 'peer');
  report.batch = batch;
  await barrier('submitted', { id: batch });
  await approve(lead, batch, true);
  await barrier('approved');

  report.stage = 'reopen-pending';
  const pendingStart = report.calls.length;
  for (let i = 0; i < 2; i++) {
    const row = await open(hr, 'hr', root, true);
    expect(row.procurement_result.pending_verification).toMatchObject([{ person_id: 'peer', display_name: '小陈', batch_request_id: batch }]);
    await pendingView(hr);
  }
  await shots(hr, 'before-check', allocationStatus(hr));
  expect(writesSince(pendingStart)).toEqual([]);
  report.checks.pending = { reopens: 2, delivered: 1, verifying: 1, unassigned: 1, allocation_form: false, writes: [] };
  await barrier('pending-reopened');

  report.stage = 'read-only-check';
  const checkStart = report.calls.length;
  const checking = response(hr, 'POST', checkPath);
  await button(allocationStatus(hr), '查看核对结果').click();
  const checked = await checking;
  expect(checked.status(), responseStatus(checked)).toBe(200);
  expect(checked.request().postData()).toBeNull();
  expect(checked.request().headers()['idempotency-key']).toBeUndefined();
  const { verification } = await checked.json();
  const validVerification =
    Boolean(verification) &&
    typeof verification === 'object' &&
    !Array.isArray(verification) &&
    Object.keys(verification).sort().join(',') === 'batch_request_id,checked_steps,outcome' &&
    verification.outcome === (committed ? 'verified_delivered' : 'verified_not_committed') &&
    verification.batch_request_id === batch &&
    Array.isArray(verification.checked_steps) &&
    verification.checked_steps.every(step => typeof step === 'string');
  expect(validVerification, 'verification payload allowlist and outcome').toBe(true);
  const safeVerification = {
    outcome: verification.outcome,
    batch_request_id: verification.batch_request_id,
    checked_steps: [...verification.checked_steps],
  };
  await resolvedView(hr, committed ? 2 : 1);
  const expectedNotice = committed
    ? '已核实交付成功，该接收人的席位已转为已交付。'
    : '已核实本次分配未成功，该席位已恢复办理入口。';
  await expect(panel(hr).getByRole('status').filter({ hasText: expectedNotice })).toBeVisible();
  await shots(hr, 'after-check', allocation(hr));
  expect(writesSince(checkStart)).toEqual([{ actor: 'hr', method: 'POST', path: checkPath, status: 200 }]);
  report.checks.verification = { ...safeVerification, method: 'POST', status: 200, body: null, allocation_form: true, other_writes: 0 };
  await barrier('checked', safeVerification);

  if (!committed) {
    report.stage = 'new-approved-batch';
    const retry = await submitBatch(hr, 'peer');
    expect(retry).not.toBe(batch);
    report.retry = retry;
    await barrier('resubmitted', { id: retry });
    await approve(lead, retry, true);
    await barrier('reapproved');
  }

  report.stage = 'final-reopen';
  const finalStart = report.calls.length;
  const final = await open(hr, 'hr', root, true);
  await resolvedView(hr, 2);
  const history = delivery(hr).getByRole('list', { name: '核对结果' });
  await expect(history).toContainText(committed ? '小陈 · 核实成功' : '小陈 · 核实未成功');
  expect(final.procurement_result.allocation_verifications).toMatchObject([{ person_id: 'peer', display_name: '小陈', batch_request_id: batch, outcome: verification.outcome }]);
  expect(final.procurement_result.deliveries.map(row => row.person_id)).toEqual(['emp', 'peer']);
  expect(writesSince(finalStart)).toEqual([]);
  if (!committed) await shots(hr, 'final', allocation(hr));
  report.checks.final = { delivered: 2, unassigned: 1, recipients: ['emp', 'peer'], writes: [] };
  const commands = writesSince(0);
  const decision = id => `${detailPath(id)}/decision`;
  const batchCommands = id => [
    ['hr', `${originalPath}/allocation-preview`], ['hr', `${originalPath}/revise`], ['lead', decision(id)],
  ];
  const expected = [
    ['hr', '/v1/assistant/procurement-intake'],
    ['hr', '/v1/assistant/conversations'], ['hr', `/v1/assistant/conversations/${report.session}/turns`],
    ['hr', `${workspaceApi}/quote`], ['hr', `${workspaceApi}/submit`],
    ['lead', decision(root)], ...batchCommands(first), ...batchCommands(batch), ['hr', checkPath],
    ...(!committed ? batchCommands(report.retry) : []),
  ];
  expect(commands.every(r => r.method === 'POST')).toBe(true);
  const successful = commands.filter(r => !(r.status === 409 && r.path.endsWith('/decision')));
  expect(successful).toEqual(expected.map(([actor, path]) => ({ actor, path, method: 'POST', status: 200 })));
  report.checks.commands = successful;
  expect(report.errors).toEqual([]);
  report.result = 'passed';
  console.log(`Edge ${report.browser.version}: ${verification.outcome}; original ${root}`);
} catch (error) {
  const name = error instanceof Error && /^[A-Za-z]+Error$|^Error$/.test(error.name) ? error.name : 'UnknownError';
  const first = error instanceof Error ? error.message.split(/\r?\n/, 1)[0].replace(/\x1b\[[0-9;]*m/g, '') : '';
  // Keep assertion type and source location, not arbitrary supplier or user content.
  const message = first.replace(/cf7:[^\s"']*/gi, '[receipt]').replace(/Bearer\s+\S+/gi, '[credential]').split(/[\{\[]/, 1)[0];
  const safeMessage = /^(?:expect\(|Timeout|No worker verification:)/.test(message)
    ? (message.match(/^expect\([^)]*\)\.[A-Za-z]+|^Timeout\s+\d+ms|^No worker verification:/)?.[0] || 'Assertion failed')
    : 'Assertion or browser operation failed';
  const stack = error instanceof Error ? [...(error.stack || '').matchAll(/(?:^|[\\/])([\w.-]+\.(?:mjs|js|ts)):(\d+):(\d+)\)?$/gm)].map(m => `${m[1]}:${m[2]}:${m[3]}`) : [];
  report.error = { stage: report.stage, name, message: safeMessage, stack };
  console.error(JSON.stringify(report.error));
  process.exitCode = 1;
} finally {
  await browser?.close();
  await save();
}
