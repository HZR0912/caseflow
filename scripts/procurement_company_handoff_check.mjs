// Destructive only within the explicitly named, disposable ten-person demo.
// Run once per fresh company demo; leave the front department for manual acceptance.
import { readFile, writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { createRequire } from 'node:module';
import { launchBrowser, parseSheet } from './procurement_company_login_check.mjs';

const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
let expect;
const area = new URL('../tmp/procurement-chat-demo/', import.meta.url);
const session = process.argv[2];
const stage = [];
const ids = [];
let browser, page, base, codes;
const check = ok => { if (!ok) throw new Error('check failed'); };
const button = name => page.getByRole('button', { name, exact: true });
const row = id => page.locator('.request-item').filter({ has: page.getByText(id.slice(0, 8), { exact: true }) });
async function read(actor, path) {
  const res = await page.request.get(base + path, { headers: { Authorization: `Bearer ${codes.get(actor)}` }, maxRedirects: 0 });
  check(res.status() === 200); return res.json();
}
async function login(actor) {
  if (await button('退出').isVisible()) await button('退出').click();
  await page.goto(base + '/approvals#/assistant');
  await page.locator('#credential').fill(codes.get(actor));
  await button('进入工作台').click();
  await expect(page.locator('.account strong')).toHaveText(actor);
}
async function submit(actor, sku, assignees, cents) {
  await login(actor);
  // Only consume stock on a new demo. Refuse to re-submit after a failed check.
  const requests = await read(actor, '/v1/approval-requests');
  check(requests.items.every(x => x.requester !== actor));
  await page.goto(base + '/approvals#/workspace/procurement');
  const panel = page.locator('.procurement-panel');
  await panel.getByLabel('用途', { exact: true }).fill('采购交接验收：' + sku);
  const line = panel.locator('fieldset').first();
  await line.getByLabel('商品', { exact: true }).selectOption(sku);
  await line.getByLabel('数量', { exact: true }).fill(String(assignees.length));
  await line.getByLabel('使用人', { exact: true }).selectOption(assignees);
  await button('获取可信报价').click();
  const response = page.waitForResponse(r => r.url() === base + '/v1/procurement/requests' && r.request().method() === 'POST');
  await button('确认报价并提交').click();
  const res = await response; check(res.ok());
  const data = await res.json(); check(/^[a-f0-9-]{36}$/i.test(data.id)); ids.push(data.id);
  check(data.snapshot.procurement.total_cents === cents);
  await page.goto(base + '/approvals#/workspace/requests');
  await expect(row(data.id)).toBeVisible(); return data.id;
}
async function inbox(actor, id, approval) {
  await login(actor);
  await button('工作台').click();
  await page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: /^我的待办/ }).click();
  const panel = page.locator('.request-list');
  const settled = panel.locator('.request-rows').or(panel.getByRole('heading', { name: '暂时没有需要你审批的申请', exact: true }));
  const refresh = panel.getByRole('button', { name: '刷新', exact: true });
  await expect(settled).toBeVisible();
  await expect(refresh).toBeEnabled();
  const refreshed = page.waitForResponse(r => r.url() === base + '/v1/approval-requests' && r.request().method() === 'GET');
  await refresh.click();
  check((await refreshed).ok());
  await expect(refresh).toBeEnabled();
  await expect(settled).toBeVisible();
  const list = await read(actor, '/v1/approval-requests');
  const eligible = list.items.some(r => r.id === id && r.can_decide === true);
  check(eligible === approval);
  if (!approval) { await expect(row(id)).toHaveCount(0); return; }
  await row(id).click();
  const note = page.getByLabel(/审批说明|审批理由/).filter({ visible: true });
  await note.fill('已核对申请人、接收人和整单报价');
  const detail = await read(actor, '/v1/approval-requests/' + id);
  const decision = page.waitForResponse(r => r.url() === base + '/v1/approval-requests/' + id + '/decision' && r.request().method() === 'POST');
  await button(detail.business?.approval?.semantics || '批准计划').click(); check((await decision).ok());
}
async function verifyEffects(actor, id, people, cents, done) {
  const detail = () => read(actor, '/v1/approval-requests/' + id);
  if (done) await expect.poll(async () => (await detail()).procurement_result?.status, { timeout: 70000 }).toBe('delivered');
  const d = await detail(), result = d.procurement_result;
  if (!done) { check(d.current_gate === 'finance' && !result?.orders?.length && !result?.delivered_seats); return; }
  check(d.status === 'succeeded' && result.orders.length === 1 && result.delivered_seats === people.length);
  check(result.deliveries.every(x => x.receipt_key) && result.deliveries.map(x => x.person_id).sort().join() === [...people].sort().join());
  const ledger = await read('finance_01', '/v1/procurement/ledger?limit=100');
  const rows = ledger.items.filter(x => x.order_id === result.orders[0] && x.entry_type === 'purchase');
  check(rows.length === 1 && rows[0].amount_cents === -cents);
}

async function purchaseEntries() {
  const ledger = await read('finance_01', '/v1/procurement/ledger?limit=100');
  check(ledger.items.length < 100);
  return ledger.items.filter(r => r.entry_type === 'purchase').map(r => `${r.order_id}:${r.amount_cents}`).sort();
}

try {
  check(/^[a-f0-9]{32}$/.test(session) && process.argv.length === 3);
  const dir = new URL(session + '/', area);
  const ready = JSON.parse(await readFile(new URL('ready.json', dir), 'utf8'));
  const sheet = await readFile(new URL('company-logins.md', area), 'utf8');
  const parsed = parseSheet(sheet);
  check(sheet.includes('`' + session + '`') && ready.status === 'ready' && parsed.entry.href === ready.url);
  await readFile(new URL('company', dir));
  base = parsed.entry.origin; codes = parsed.codes;
  check(['employee_03','employee_04','manager_01','manager_02','senior_manager_01','finance_01'].every(x => codes.has(x)));
  // An exclusive run marker is intentionally retained on failure as well as success.
  await writeFile(new URL('handoff-check-started', dir), '', { flag: 'wx', mode: 0o600 });
  browser = await launchBrowser(); // Sanitizes browser debug settings before Playwright is loaded.
  ({ expect } = require('@playwright/test'));
  page = await browser.newPage(); page.setDefaultTimeout(15000);
  stage.push('employee_submit');
  const a = await submit('employee_03', 'ci-seat', ['employee_03'], 5500);
  stage.push('other_manager_excluded'); await inbox('manager_01', a, false);
  stage.push('manager_decision'); await inbox('manager_02', a, true);
  stage.push('employee_delivery'); await verifyEffects('employee_03', a, ['employee_03'], 5500, true);
  stage.push('first_inbox_cleared'); await inbox('manager_02', a, false);
  stage.push('manager_submit');
  const before = await purchaseEntries();
  const recipients = ['employee_03', 'employee_04'];
  const b = await submit('manager_02', 'design-seat', recipients, 519800);
  stage.push('applicant_excluded'); await inbox('manager_02', b, false);
  stage.push('finance_waits'); await inbox('finance_01', b, false);
  stage.push('senior_decision'); await inbox('senior_manager_01', b, true);
  stage.push('no_early_payment'); await expect.poll(async () => (await read('manager_02','/v1/approval-requests/' + b)).current_gate, { timeout: 40000 }).toBe('finance');
  await verifyEffects('manager_02', b, recipients, 519800, false);
  check((await purchaseEntries()).join() === before.join());
  stage.push('senior_inbox_cleared'); await inbox('senior_manager_01', b, false);
  stage.push('finance_decision'); await inbox('finance_01', b, true);
  stage.push('manager_delivery'); await verifyEffects('manager_02', b, recipients, 519800, true);
  check((await purchaseEntries()).length === before.length + 1);
  stage.push('finance_inbox_cleared'); await inbox('finance_01', b, false);
  stage.push('passed');
} catch {
  process.exitCode = 1;
} finally {
  await browser?.close();
  // Only the closed set of stages above and validated IDs are written, never exceptions or login data.
  const report = { passed: stage.at(-1) === 'passed', stages: stage, requests: ids };
  check(Object.keys(report).sort().join(',') === 'passed,requests,stages' && report.stages.every(s => /^[a-z_]{1,32}$/.test(s)) && report.requests.every(id => /^[a-f0-9-]{36}$/.test(id)));
  const output = JSON.stringify(report, null, 2);
  check(!/bearer\s+|(?:sk-|ghp_|github_pat_|AKIA|xox[baprs]-|eyJhbGci)[\w-]{8,}/i.test(output));
  if (codes && [...codes.values()].every(code => !output.includes(code))) {
    await writeFile(new URL('handoff-' + randomUUID() + '.json', area), output, { flag: 'wx', mode: 0o600 });
  }
  console.log(output);
}
