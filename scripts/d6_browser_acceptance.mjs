// Real Edge and local HTTP. No request interception, injected responses or fixed business form.
import { createRequire } from 'node:module';
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
const require = createRequire(path.resolve('apps/web/package.json'));
const { chromium, expect: baseExpect } = require('@playwright/test');
const expect = baseExpect.configure({ timeout: 30000 });
const config = JSON.parse(process.env.CASEFLOW_D6_BROWSER);
await mkdir(config.output, { recursive: true });
const browser = await chromium.launch({ headless: true, channel: process.platform === 'win32' ? 'msedge' : undefined });
const page = await browser.newPage({ viewport: { width: config.mobile ? 390 : 1440, height: 1000 } });
const report = { action: config.action, requests: [], errors: [], result: 'running' };
page.on('pageerror', e => report.errors.push(String(e)));
page.on('response', r => { const u = new URL(r.url()); if (u.pathname.startsWith('/v1/')) report.requests.push({ path: u.pathname, method: r.request().method(), status: r.status() }); });
async function login() { await page.locator('#credential').fill(config.actor || 'hr'); await page.locator('.login-submit').click(); }
try {
  await page.goto(config.baseUrl + '/approvals' + (config.hash || ''));
  await login();
  const toggle = page.getByRole('button', { name: '办事助手', exact: true });
  if (await toggle.getAttribute('aria-pressed') !== 'true') await toggle.click();
  if (config.hash && new URL(page.url()).hash !== config.hash) await page.evaluate(h => location.hash = h, config.hash);
  await expect(page.getByRole('button', { name: '重新读取', exact: true })).toBeEnabled();
  if (config.action === 'suggest') {
    await page.getByLabel('业务类型').locator(`[data-business="${config.operation === 'offboarding' ? 'offboarding' : 'role_change'}"]`).click();
    await page.getByRole('button', { name: '新建办理会话', exact: true }).click();
    await page.getByLabel('描述需求').fill(config.goal);
    const saved = page.waitForResponse(r => r.url().endsWith('/turns') && r.request().method() === 'POST');
    await page.getByRole('button', { name: '保存本轮需求', exact: true }).click();
    expect((await saved).status()).toBe(200);
    await expect(page.getByRole('button', { name: '查证本轮需求', exact: true })).toBeEnabled();
    const queried = page.waitForResponse(r => r.url().endsWith('/runs') && r.request().method() === 'POST');
    await page.getByRole('button', { name: '查证本轮需求', exact: true }).click();
    const response = await queried;
    expect(response.status()).toBe(200);
    report.model_run = await response.json();
    expect(report.model_run.status, JSON.stringify(report.model_run)).toBe('completed');
    expect(report.model_run.mode).toBe(config.expectedMode || 'model');
    await expect(page.getByLabel('人员交接与授权建议')).toBeVisible();
    if (config.blocked) {
      await expect(page.getByLabel('人员交接与授权建议')).toContainText('存在阻塞');
      await expect(page.getByRole('button', { name: '采用查证建议并生成方案', exact: true })).toHaveCount(0);
    } else {
      await expect(page.getByRole('button', { name: '采用查证建议并生成方案', exact: true })).toBeEnabled();
    }
    expect(report.requests.some(r => /\/(proposals|confirmations|submissions)$/.test(r.path) && r.method === 'POST')).toBe(false);
  } else if (config.action === 'prepare') {
    const queried = page.waitForResponse(r => r.url().includes('/personnel-draft/'));
    const proposed = page.waitForResponse(r => r.url().endsWith('/proposals') && r.request().method() === 'POST');
    await page.getByRole('button', { name: '采用查证建议并生成方案', exact: true }).click();
    const draftResponse = await queried;
    expect(draftResponse.status(), await draftResponse.text()).toBe(200);
    report.draft = await draftResponse.json();
    const response = await proposed;
    expect(response.status(), await response.text()).toBe(200);
    report.proposal_input = response.request().postDataJSON();
    report.proposal = await response.json();
    expect(report.proposal_input.request).toEqual(report.draft.request);
    expect(report.proposal_input.request.model_source.turn_key).toBe(config.modelTurn);
    expect(report.proposal.preview.personnel.context_digest).toBe(report.draft.context_digest);
    report.fields_overwritten_by_test = [];
    await expect(page.getByLabel('方案区')).toContainText(config.modelTurn);
    await expect(page.getByRole('button', { name: '确认并提交', exact: true })).toBeEnabled();
  } else if (config.action === 'submit') {
    // r5 (2026-11-11): one explicit click confirms this version and submits it under the confirmation key.
    const confirming = page.waitForResponse(r => r.url().endsWith('/confirmations') && r.request().method() === 'POST');
    const submitted = page.waitForResponse(r => r.url().endsWith('/submissions') && r.request().method() === 'POST');
    await page.getByRole('button', { name: '确认并提交', exact: true }).click();
    expect((await confirming).status()).toBe(200);
    const response = await submitted;
    expect(response.status(), await response.text()).toBe(200);
    report.submission = (await response.json()).request_ref;
    await expect(page.getByLabel('活动区')).toContainText(report.submission.id);
    await page.reload(); await login();
    await expect(page.getByLabel('活动区')).toContainText(report.submission.id);
    if (config.repeatSubmit) {
      const repeated = page.waitForResponse(r => r.url().endsWith('/submissions') && r.request().method() === 'POST');
      await page.getByRole('button', { name: '提交或恢复原确认申请', exact: true }).click();
      const replay = await repeated;
      expect(replay.status(), await replay.text()).toBe(200);
      report.repeated_submission = (await replay.json()).request_ref;
      expect(report.repeated_submission).toEqual(report.submission);
    }
  } else if (config.action === 'observe') {
    await expect(page.getByLabel('活动区')).toContainText(config.pid);
    await expect(page.getByLabel('方案区')).toContainText(config.modelTurn);
  }
  report.hash = new URL(page.url()).hash;
  await page.screenshot({ path: path.join(config.output, 'page.png'), fullPage: true });
  await page.setViewportSize({ width: config.mobile ? 1440 : 390, height: 1000 });
  await page.screenshot({ path: path.join(config.output, config.mobile ? 'desktop.png' : 'mobile.png'), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(report.errors).toEqual([]); report.result = 'passed';
} catch (error) {
  report.result = 'failed'; report.failure = String(error);
  report.text = await page.locator('body').innerText().catch(() => '');
  await page.screenshot({ path: path.join(config.output, 'failure.png'), fullPage: true }).catch(() => {});
  throw error;
} finally {
  await writeFile(path.join(config.output, 'network-and-result.json'), JSON.stringify(report, (k, v) =>
    ['auto_confirmation', 'confirmation', 'credential'].includes(k) && typeof v === 'string' ? '<opaque omitted>' : v, 2));
  await browser.close();
}
