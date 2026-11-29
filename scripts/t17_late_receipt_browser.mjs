// Read back the same closed purchase in real Edge before and after the API supplement.
import { createRequire } from 'node:module';
import { readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const { chromium, expect } = createRequire(new URL('../apps/web/package.json', import.meta.url))('@playwright/test');
const { origin, output, root, session, order, batches } = JSON.parse(process.env.CASEFLOW_T17_BROWSER);
const osKeys = ['SYSTEMROOT', 'WINDIR', 'PATH', 'COMSPEC', 'PATHEXT', 'PROGRAMFILES',
  'PROGRAMFILES(X86)', 'PROGRAMDATA', 'LOCALAPPDATA', 'USERPROFILE', 'APPDATA', 'HOME',
  'HOMEDRIVE', 'HOMEPATH', 'SYSTEMDRIVE', 'NUMBER_OF_PROCESSORS', 'OS', 'PROCESSOR_ARCHITECTURE',
  'TEMP', 'TMP', 'NO_PROXY'];
const edgeEnv = Object.fromEntries(osKeys.filter(key => Object.hasOwn(process.env, key))
  .map(key => [key, process.env[key]]));
if (!Object.keys(process.env).every(key => key === 'CASEFLOW_T17_BROWSER' || Object.hasOwn(edgeEnv, key))
    || !/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw Error('Invalid Edge test environment');

const listing = '/v1/procurement/requests';
const detail = `/v1/approval-requests/${root}`;
const lateReceipts = `${listing}/${root}/late-receipts`;
const conversation = `/v1/assistant/conversations/${session}`;
const unfinishedPath = `${conversation}/unfinished`;
const followupPath = `${conversation}/followup/approval/${root}`;
const responseScope = endpoint => {
  if ([listing, '/v1/approval-requests'].includes(endpoint)) return 'list';
  if ([detail, unfinishedPath, followupPath, lateReceipts].includes(endpoint)) return 'whole';
  return null;
};
const credentialFree = (data, scope) => {
  // Legacy list rows also carry execution metadata outside these public projections.
  const checked = scope === 'list'
    ? data.items.map(({ manual_closure, business }) => ({ manual_closure, business }))
    : data;
  return !JSON.stringify(checked).includes('cf7:');
};
const report = { result: 'failed', calls: [], checks: {} };
const pageErrors = [];
const bodyChecks = [];
const pendingCalls = new WeakMap();
const file = name => path.join(output, name);
const save = () => writeFile(file('network-and-result.json'), JSON.stringify(report, null, 2));
const button = (scope, name) => scope.getByRole('button', { name, exact: true });
const response = (page, endpoint, method = 'GET') => page.waitForResponse(r =>
  r.request().method() === method && new URL(r.url()).origin === origin && new URL(r.url()).pathname === endpoint);
const workspace = page => page.locator('.procurement-panel');
const history = page => workspace(page).getByRole('region', { name: '已结案历史' });
const outcome = page => workspace(page).getByRole('region', { name: '真实采购交付' });
const closedStatus = section => section.getByRole('status').filter({ hasText: '已人工结案' });
const todos = page => workspace(page).getByRole('heading', { name: '采购进度与待办', exact: true })
  .locator('xpath=following-sibling::ul[1]').getByRole('button');
const forbiddenActions = /确认人工结案|批准当前关口|拒绝|核对本批分配|确认并提交本批审批|查看核对结果|核对保留效果与原补正流程/;
const fmt = value => new Date(value).toLocaleString('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit',
});

async function awaitSupplierReceipt() {
  await writeFile(file('closure-observed.new'), '{}');
  await rename(file('closure-observed.new'), file('closure-observed.json'));
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    try { return JSON.parse(await readFile(file('closure-observed-verified.json'), 'utf8')).seat; }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    await sleep(100);
  }
  throw Error('Supplier receipt did not land');
}

async function assertBodylessCheck(result) {
  const request = result.request();
  expect(request.postData() === null).toBe(true);
  expect(new URL(request.url()).search === '').toBe(true);
  expect(!JSON.stringify(request.headers()).includes('cf7:')).toBe(true);
  const row = await json(result);
  expect(row.id).toBe(root);
  return row;
}

async function checkLateReceipts(page) {
  const check = button(workspace(page), '核对迟到回执');
  const posted = response(page, lateReceipts, 'POST');
  await check.click();
  const row = await assertBodylessCheck(await posted);
  expect(row.late_receipt_result).toEqual({ checked: 1, recorded: 1, duplicate: 0, unmatched: 0 });
  expect(row.can_check_late_receipts).toBe(false);
  await expect(outcome(page)).toContainText(/目前已确认\s+3\/3\s+席/);
  await expect(check).toHaveCount(0);
}

function observe(page, view) {
  page.on('pageerror', () => pageErrors.push(view));
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.origin !== origin || !url.pathname.startsWith('/v1/')) return;
    const row = { view, path: url.pathname, method: request.method(), status: null };
    pendingCalls.set(request, row);
    report.calls.push(row);
  });
  page.on('response', result => {
    const row = pendingCalls.get(result.request());
    if (!row) return;
    row.status = result.status();
    const scope = responseScope(row.path);
    if (scope && result.status() === 200) {
      bodyChecks.push(result.json().then(data => credentialFree(data, scope), () => false));
    }
  });
}

async function json(pending) {
  const result = await pending;
  expect(result.status()).toBe(200);
  const data = await result.json();
  const scope = responseScope(new URL(result.url()).pathname);
  expect(credentialFree(data, scope), 'checked projections contain no internal execution key').toBe(true);
  return data;
}

async function login(page, credential = 'hr') {
  await page.locator('#credential').fill(credential);
  await button(page, '进入工作台').click();
}

async function loadWorkspace(page, { reload = false, actor = 'hr' } = {}) {
  if (reload) await page.reload();
  else await page.goto(`${origin}/approvals#procurement`);
  const listed = response(page, listing);
  await login(page, actor);
  return (await json(listed)).items;
}

async function openOriginal(page) {
  const opened = response(page, detail);
  await button(history(page), root).click();
  const row = await json(opened);
  expect(row.id).toBe(root);
  await expect(workspace(page).getByRole('heading', { name: `申请 ${root}`, exact: true })).toBeVisible();
  await expect(outcome(page).getByRole('heading', { name: '已人工结案', exact: true })).toBeVisible();
  return row;
}

async function loadAssistant(page, reload = false) {
  if (reload) await page.reload();
  else await page.goto(`${origin}/approvals#/assistant/${session}`);
  const unfinished = response(page, unfinishedPath);
  const followup = response(page, followupPath);
  await login(page);
  const [work, feed] = await Promise.all([json(unfinished), json(followup)]);
  expect(work.items).toHaveLength(0);
  expect(feed.facts.progress.state).toBe('manually_closed');
  expect(feed.facts.remaining).toBeNull();
  expect(feed.actions.map(action => action.id)).toEqual(['open_request']);
  const section = page.getByRole('region', { name: '提交后跟进' }).filter({ hasText: root });
  await expect(closedStatus(section)).toBeVisible();
  await expect(button(section, '进入原办理流程核对')).toBeVisible();
  await expect(page.getByRole('article', { name: '未办完申请' })).toHaveCount(0);
  await expect(section.getByRole('button', { name: forbiddenActions })).toHaveCount(0);
  return section;
}

async function noActions(page) {
  const panel = workspace(page);
  await expect(panel.getByRole('form', { name: /人工结案|分配已付席位/ })).toHaveCount(0);
  await expect(panel.getByLabel('审批理由')).toHaveCount(0);
  await expect(panel.getByRole('button', { name: forbiddenActions })).toHaveCount(0);
}

async function assertSideBySide(page, late) {
  const final = outcome(page);
  await expect(final).toContainText(/结案时\s+2\/3\s+席\s*·\s*目前已确认\s+3\/3\s+席/);
  const seats = final.getByRole('list', { name: '结案席位', exact: true }).getByRole('listitem');
  await expect(seats).toHaveCount(3);
  await expect(seats.filter({ hasText: /·\s*已交付\s*·/ })).toHaveCount(2);
  await expect(seats.filter({ hasText: /小陈\s*·\s*结案时未核实/ })).toHaveCount(1);
  const supplement = final.getByRole('list', { name: '结案后补记回执', exact: true }).getByRole('listitem');
  await expect(supplement).toHaveCount(1);
  await expect(supplement).toContainText(late.seat_id);
  const received = fmt(late.received_at);
  await expect(supplement.getByText('交付时间：未知（未以回执接收时间替代）', { exact: true })).toBeVisible();
  await expect(supplement.getByText(`回执接收时间：${received}`, { exact: true })).toBeVisible();
  await noActions(page);
}

let browser;
try {
  report.stage = 'launch';
  browser = await chromium.launch({
    channel: 'msedge', headless: true, args: ['--disable-background-networking'], env: edgeEnv,
  });
  report.browser = { channel: 'msedge', version: browser.version() };
  const hr = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  const assistant = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  const security = await browser.newPage();
  for (const [page, view] of [[hr, 'workspace'], [assistant, 'assistant'], [security, 'closure-operator']]) {
    page.setDefaultTimeout(15_000);
    observe(page, view);
  }

  report.stage = 'before-supplement';
  await loadWorkspace(hr);
  const initial = await openOriginal(hr);
  const baseline = initial.manual_closure;
  expect(initial.can_check_late_receipts).toBe(false);
  await expect(button(workspace(hr), '核对迟到回执')).toHaveCount(0);
  expect([baseline.delivered_seats, baseline.expected_seats, baseline.unverified_seats]).toEqual([2, 3, 1]);
  expect(baseline.late_receipts).toHaveLength(0);
  await expect(outcome(hr)).toContainText(/已交付\s+2\s*\/\s*3\s+席/);
  await loadAssistant(assistant);
  report.checks.baseline_closed = true;

  report.stage = 'check-late-receipt-in-edge';
  await loadWorkspace(security, { actor: 'security' });
  const eligible = await openOriginal(security);
  expect(eligible.can_check_late_receipts).toBe(true);
  expect(eligible.manual_closure.current_delivered_seats).toBe(2);
  await expect(outcome(security)).toContainText(/已交付\s+2\s*\/\s*3\s+席\s*·\s*结案时未核实\s+1\s+席/);
  await expect(button(workspace(security), '核对迟到回执')).toBeEnabled();
  await noActions(security);
  const seat = await awaitSupplierReceipt();
  await checkLateReceipts(security);
  report.checks.bodyless_browser_check = true;

  report.stage = 'reload-workspace-and-assistant';
  const start = report.calls.length;
  const section = await loadAssistant(assistant, true);
  const family = new Set([root, ...batches]);
  const listed = await loadWorkspace(hr, { reload: true });
  const active = listed.filter(row => !row.manually_closed && !row.manual_closure);
  expect(active.some(row => family.has(row.id))).toBe(false);
  await expect(todos(hr)).toHaveCount(active.length);
  await expect(button(history(hr), root)).toBeVisible();
  await expect(button(history(hr), batches.at(-1))).toHaveCount(0);
  await expect(history(hr).getByRole('listitem').filter({ has: button(hr, root) }))
    .toContainText(/结案时\s+2\/3\s*·\s*目前已确认\s+3\/3\s+席/);
  report.checks.workspace_history = true;

  report.stage = 'reopen-original';
  const reopened = await openOriginal(hr);
  const closed = reopened.manual_closure;
  expect([closed.delivered_seats, closed.expected_seats, closed.unverified_seats]).toEqual([2, 3, 1]);
  expect([closed.current_delivered_seats, closed.current_unverified_seats]).toEqual([3, 0]);
  expect(closed.orders).toEqual([order]);
  expect(JSON.stringify(closed.seats) === JSON.stringify(baseline.seats)).toBe(true);
  expect(closed.closed_at === baseline.closed_at).toBe(true);
  expect(reopened.procurement_result.delivered_seats).toBe(2);
  expect(closed.late_receipts).toHaveLength(1);
  const [late] = closed.late_receipts;
  expect([late.person_id, late.batch_request_id, late.order_id, late.seat_id])
    .toEqual(['peer', batches.at(-1), order, seat]);
  expect(late.delivered_at).toBeNull();
  expect(Date.parse(late.received_at)).toBeGreaterThan(Date.parse(closed.closed_at));
  await loadWorkspace(security, { reload: true, actor: 'security' });
  const operator = await openOriginal(security);
  expect(operator.can_check_late_receipts).toBe(false);
  await expect(button(workspace(security), '核对迟到回执')).toHaveCount(0);
  expect(Boolean(operator.can_manual_close || operator.can_decide || operator.allocation_scope?.available)).toBe(false);
  await noActions(security);

  report.stage = 'capture-desktop-and-mobile';
  for (const [size, width, height] of [['desktop', 1440, 1080], ['mobile', 390, 844]]) {
    await hr.setViewportSize({ width, height });
    await assistant.setViewportSize({ width, height });
    await assertSideBySide(hr, late);
    await expect(closedStatus(section)).toBeVisible();
    const final = outcome(hr);
    await final.screenshot({ path: file(`reopened-late-receipt-${size}.png`),
      mask: [final.getByText(/^结案原因：/)] });
    await closedStatus(section).screenshot({ path: file(`assistant-closed-${size}.png`) });
  }
  report.checks.closure_snapshot = true;
  report.checks.separate_timestamps = true;
  report.checks.assistant_readonly = true;
  const readOnly = row => ['GET', 'HEAD', 'OPTIONS'].includes(row.method);
  const expectedPost = { view: 'closure-operator', path: lateReceipts, method: 'POST', status: 200 };
  expect(report.calls.filter(row => !readOnly(row))).toEqual([expectedPost]);
  expect(report.calls.slice(start).every(readOnly)).toBe(true);
  report.checks.readback_no_mutations = true;

  report.stage = 'probe-duplicate';
  // Once the UI hides the check button, verify idempotency at the API boundary.
  const duplicateResponse = response(security, lateReceipts, 'POST');
  await security.evaluate(endpoint => fetch(endpoint, {
    method: 'POST', headers: { Authorization: 'Bearer security' },
  }).then(result => result.status), lateReceipts);
  const duplicate = await assertBodylessCheck(await duplicateResponse);
  expect(duplicate.late_receipt_result).toEqual({ checked: 1, recorded: 0, duplicate: 1, unmatched: 0 });
  expect(duplicate.manual_closure.current_delivered_seats).toBe(3);
  expect(duplicate.manual_closure.late_receipts).toHaveLength(1);
  expect(report.calls.filter(row => !readOnly(row))).toEqual([expectedPost, expectedPost]);
  report.checks.duplicate_no_double_count = true;
  expect((await Promise.all(bodyChecks)).every(Boolean), 'browser JSON responses are credential-free').toBe(true);
  expect(pageErrors).toHaveLength(0);
  report.result = 'passed';
  console.log(`Edge ${report.browser.version}: closed at 2/3, now confirmed 3/3; original ${root}`);
} catch (error) {
  // Assertion messages may contain response bodies or DOM text. Keep only source coordinates.
  const source = error instanceof Error ? [...(error.stack || '').matchAll(/t17_late_receipt_browser\.mjs:(\d+):(\d+)/g)]
    .map(match => `${match[1]}:${match[2]}`) : [];
  console.error(JSON.stringify({ stage: report.stage, source }));
  process.exitCode = 1;
} finally {
  await browser?.close();
  await save();
}
