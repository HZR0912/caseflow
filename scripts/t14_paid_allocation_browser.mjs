// Edge on one original, sequentially or with two earlier reviews still open.
// Python approves through the public API and snapshots the supplier at each barrier.
import { createRequire } from 'node:module';
import { readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const { chromium, expect } = createRequire(path.resolve('apps/web/package.json'))('@playwright/test');
const { origin, output, race } = JSON.parse(process.env.CASEFLOW_T14_BROWSER);
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw Error('Loopback only');
const file = name => path.join(output, name);
const report = { result: 'failed', calls: [], errors: [], views: [] };
const save = () => writeFile(file('network-and-result.json'), JSON.stringify(report, null, 2));
const button = (tab, name) => tab.getByRole('button', { name, exact: true });
const panel = tab => tab.locator('.procurement-panel');
const form = tab => panel(tab).getByRole('form', { name: '分配已付席位' });
const outcome = tab => panel(tab).getByRole('region', { name: '真实采购交付' });
const response = (tab, method, endpoint) => tab.waitForResponse(r =>
  r.request().method() === method && new URL(r.url()).pathname === endpoint);
let browser, root, order, proof, workspaceUrl, detailPath, originalPath;

async function barrier(name, value = {}) {
  await save();
  await writeFile(file(`${name}.new`), JSON.stringify(value));
  await rename(file(`${name}.new`), file(`${name}.json`));
  const until = Date.now() + 75_000;
  while (Date.now() < until) {
    try { return JSON.parse(await readFile(file(`${name}-verified.json`), 'utf8')); }
    catch (e) { if (e.code !== 'ENOENT') throw e; }
    await sleep(100);
  }
  throw Error(`No worker verification: ${name}`);
}
async function tab(label) {
  const p = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  p.setDefaultTimeout(5_000);
  p.on('pageerror', e => report.errors.push(String(e)));
  p.on('response', r => {
    const req = r.request(), url = new URL(r.url());
    if (url.origin !== origin || !url.pathname.startsWith('/v1/')) return;
    const row = { tab: label, path: url.pathname, method: req.method(), status: r.status() };
    if (/\/(allocation-preview|revise)$/.test(row.path)) {
      row.body = req.postDataJSON(); row.key = req.headers()['idempotency-key'];
    }
    report.calls.push(row);
  });
  return p;
}
async function login(p) {
  await p.locator('#credential').fill('hr');
  const loaded = response(p, 'GET', '/v1/workspace/capabilities');
  await button(p, '进入工作台').click();
  expect((await loaded).status()).toBe(200);
}
async function shots(p, name, target) {
  for (const [kind, width, height] of [['desktop', 1440, 1080], ['mobile', 390, 844]]) {
    await p.setViewportSize({ width, height });
    await target.scrollIntoViewIfNeeded();
    await expect(target).toBeInViewport();
    await p.screenshot({ path: file(`${name}-${kind}.png`) });
  }
  await p.setViewportSize({ width: 1440, height: 1080 });
}
async function openOriginal(p, { reload = false } = {}) {
  if (reload) await p.reload(); else await p.goto(workspaceUrl);
  const read = response(p, 'GET', detailPath);
  await login(p);
  const res = await read;
  expect(res.status()).toBe(200);
  const row = await res.json();
  expect(row.id).toBe(root);
  await expect(panel(p).getByRole('heading', { name: `申请 ${root}`, exact: true })).toBeVisible();
  await expect(panel(p).getByRole('region', { name: '对话采购草稿' })).toContainText(root);
  return row;
}
async function progress(p, count, deliveries) {
  const result = outcome(p);
  await expect(result).toContainText(`已交付 ${count} / 3 席`);
  await expect(result).toContainText(`待交付 ${3 - count} 席`);
  await expect(result.locator('li')).toHaveCount(count);
  for (const { person_id, seat_id, receipt_key } of deliveries) {
    const li = result.locator('li').filter({ hasText: receipt_key });
    await expect(li).toContainText(`使用人 ${person_id}`);
    await expect(li).toContainText(`席位 ${seat_id}`);
  }
  report.views.push({ root, count, pending: 3 - count, deliveries });
}
async function review(p, person) {
  const f = form(p);
  await expect(f).toContainText(order);
  await f.getByLabel('本批接收人').selectOption([person]);
  await expect(button(f, '确认并提交本批审批')).toBeDisabled();
  const pending = response(p, 'POST', `${originalPath}/allocation-preview`);
  await button(f, '核对本批分配').click();
  const res = await pending;
  expect(res.status()).toBe(200);
  const reviewed = await res.json();
  expect(reviewed).toMatchObject({ paid_cents: 16500, approval_total_cents: 16500, remaining_payable_cents: 0,
    reused_licenses: [{ order_id: order, item_id: 'ci-seat', quantity: 1, assignee_ids: [person] }] });
  expect(res.request().postDataJSON()).toMatchObject({ allocation_order_id: order, payment_proof: proof, expected_total_cents: 0,
    lines: [{ item_id: 'ci-seat', quantity: 1, reuse_order_id: order, assignee_ids: [person] }] });
  await expect(f).toContainText(`本批 1 席：${person}`);
  await expect(f).toContainText('新增应付 ¥0.00');
  expect(reviewed.allocation_review).toMatch(/^[0-9a-f]{64}$/);
  return { ...res.request().postDataJSON(), allocation_review: reviewed.allocation_review };
}
async function confirm(p, raw, status) {
  const pending = response(p, 'POST', `${originalPath}/revise`);
  await button(form(p), '确认并提交本批审批').click();
  const res = await pending;
  expect(res.request().postDataJSON()).toEqual(raw);
  expect(res.request().headers()['idempotency-key']).toBeTruthy();
  expect(res.status()).toBe(status);
  return res.json();
}

try {
  browser = await chromium.launch({ channel: 'msedge', headless: true, args: ['--disable-background-networking'] });
  report.browser = { channel: 'msedge', version: browser.version() };
  const main = await tab('main');
  report.stage = 'assistant-to-workbench';
  await main.goto(`${origin}/approvals#/assistant`);
  await login(main);
  const intake = response(main, 'POST', '/v1/assistant/procurement-intake');
  await main.getByRole('textbox', { name: /采购咨询或办理|直接说要办的事/ }).fill('请现在先买 3 席 ci-seat 用于研发构建，人员下周再定，本次预算最多 200 元。');
  await button(main, '发送').click();
  expect((await intake).status()).toBe(200);
  const draft = main.getByRole('region', { name: '已保存采购草稿' });
  await expect(draft).toContainText(/ci-seat\s+3\s+席.*待指定\s+3\s+人/);
  const session = new URL(main.url()).hash.split('/').at(-1);
  const api = `/v1/assistant/conversations/${session}/procurement-workspace`;
  const saved = response(main, 'GET', api);
  await button(draft, '去采购工作台').click();
  expect(await (await saved).json()).toMatchObject({ request_ref: null, draft: { assignment_intent: 'buy_then_assign',
    lines: [{ item_id: 'ci-seat', quantity: 3, assignee_ids: [] }] } });
  const ws = panel(main).getByRole('region', { name: '对话采购草稿' });
  await expect(ws).toContainText('先买后分配');
  workspaceUrl = main.url();
  const quoteResponse = () => response(main, 'POST', `${api}/quote`);
  const quote = quoteResponse();
  await button(panel(main), '获取可信报价').click();
  expect((await (await quote).json()).total_cents).toBe(16500);
  const submitted = response(main, 'POST', `${api}/submit`);
  await button(panel(main), '确认报价并提交').click();
  const res = await submitted;
  expect(res.status()).toBe(200);
  expect(res.request().postDataJSON().draft).toMatchObject({ assignment_intent: 'buy_then_assign', lines: [{ item_id: 'ci-seat', quantity: 3, assignee_ids: [] }] });
  root = (await res.json()).request_ref.id;
  report.original = root;
  detailPath = `/v1/approval-requests/${root}`;
  originalPath = `/v1/procurement/requests/${root}`;
  const unpaid = await openOriginal(main, { reload: true });
  expect(unpaid.status).toBe('awaiting_approval');
  expect(unpaid.procurement_result).toMatchObject({ expected_seats: 3, delivered_seats: 0, orders: [] });
  await expect(form(main)).toHaveCount(0);
  await barrier('original', { root, session });

  report.stage = 'paid-stock';
  const paid = await openOriginal(main, { reload: true });
  expect(paid.procurement_result.status).toBe('purchased_unassigned');
  expect(paid.allocation_scope.available).toBe(true);
  order = paid.allocation_scope.order_id; proof = paid.revision_scope.payment_proof;
  await progress(main, 0, []);
  await shots(main, '00-paid', form(main));
  const first = await review(main, 'emp');
  let stale, duplicate, second, next = main;
  if (race) {
    stale = await tab('stale-emp'); next = await tab('next-peer');
    await openOriginal(stale); await openOriginal(next);
    duplicate = await review(stale, 'emp');
    second = await review(next, 'peer');
    await shots(next, '01-reviewed-peer', form(next));
  }
  await barrier('reviews', { root, order });

  report.stage = 'first-batch';
  const one = await confirm(main, first, 200);
  await expect(panel(main).getByLabel('分配状态')).toContainText('上一批');
  await expect(outcome(main)).toContainText('已交付 0 / 3 席');
  const afterOne = await barrier('first', { id: one.id });
  await openOriginal(main, { reload: true });
  await progress(main, 1, afterOne.deliveries);
  await shots(main, '02-one-delivered', outcome(main));

  if (race) {
    report.stage = 'stale-must-stop';
    const rejected = await confirm(stale, duplicate, 409);
    expect(rejected.detail).toBe('procurement_assignee_already_licensed');
    await expect(panel(stale).getByRole('alert')).toContainText('已持有');
    await progress(stale, 1, afterOne.deliveries);
    await expect(button(form(stale), '确认并提交本批审批')).toBeDisabled();
    await shots(stale, '03-stale', panel(stale).getByRole('alert'));
    await barrier('stale', { reason: rejected.detail });
    report.stage = 'review-still-valid';
  } else {
    report.stage = 'review-on-reopened-original';
    second = await review(main, 'peer');
    await shots(main, '03-second-review', form(main));
    await barrier('second-review');
  }
  const two = await confirm(next, second, 200);
  await expect(panel(next).getByLabel('分配状态')).toContainText('上一批');
  await expect(outcome(next)).toContainText('已交付 1 / 3 席');
  const afterTwo = await barrier('second', { id: two.id });
  const final = await openOriginal(main, { reload: true });
  expect(final.procurement_result.deliveries).toEqual(afterTwo.deliveries);
  await progress(main, 2, afterTwo.deliveries);
  await shots(main, '04-two-delivered', outcome(main));
  const callsBeforeReopen = report.calls.length;
  await openOriginal(main, { reload: true });
  const f = form(main);
  await f.getByLabel('本批接收人').selectOption(['emp']);
  const refused = response(main, 'POST', `${originalPath}/allocation-preview`);
  await button(f, '核对本批分配').click();
  const denied = await refused;
  expect(denied.status()).toBe(409);
  const { detail: reason } = await denied.json();
  expect(reason).toBe('procurement_assignee_already_licensed');
  await expect(panel(main).getByRole('alert')).toContainText('已持有');
  await expect(button(form(main), '确认并提交本批审批')).toBeDisabled();
  await shots(main, '05-reopened-refusal', panel(main).getByRole('alert'));
  const writes = report.calls.slice(callsBeforeReopen).filter(r => r.method !== 'GET' && r.path.startsWith('/v1/procurement/requests') && !r.path.endsWith('/allocation-preview'));
  expect(writes).toEqual([]);
  report.reopened_refusal = { reason, commands: writes.length };
  expect(report.calls.filter(r => r.path.endsWith('/allocation-preview'))).toHaveLength(race ? 4 : 3);
  expect(report.calls.filter(r => r.path.endsWith('/revise')).map(r => r.status)).toEqual(race ? [200, 409, 200] : [200, 200]);
  expect(report.calls.filter(r => r.method === 'POST' && (r.path.endsWith('/procurement-workspace/submit') || r.path === '/v1/procurement/requests'))).toHaveLength(1);
  // No further quote is requested. The same response wait must stop at the page SLA.
  if (!race) await expect(quoteResponse()).rejects.toThrow(/Timeout 5000ms exceeded/);
  expect(report.errors).toEqual([]);
  report.result = 'passed';
} catch (error) {
  report.error = String(error); console.error(error); process.exitCode = 1;
} finally {
  await browser?.close();
  await save();
}
