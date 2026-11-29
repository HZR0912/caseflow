import { createRequire } from 'node:module';
import path from 'node:path';

const require = createRequire(path.resolve('apps/web/package.json'));
const { chromium, expect } = require('@playwright/test');
const [base, sid] = process.argv.slice(2);
const browser = await chromium.launch({ channel: process.platform === 'win32' ? 'msedge' : undefined });
const button = (page, name) => page.getByRole('button', { name, exact: true });
async function login(page, actor) {
  await page.goto(`${base}/approvals#/workspace/home`);
  await page.locator('#credential').fill(actor);
  const response = page.waitForResponse(r => r.url().endsWith('/workspace/capabilities'));
  await page.locator('.login-submit').click();
  const caps = await (await response).json();
  expect(caps.member_active).toBe(true);
  expect(actor === 'emp' ? caps.can_request_procurement : caps.can_review_requests).toBe(true);
  await expect(page.locator('.login-card')).toHaveCount(0);
  if (actor === 'emp') await page.evaluate(id => { location.hash = `/assistant/${id}`; }, sid);
}
try {
  const emp = await browser.newContext();
  const a = await emp.newPage();
  const b = await emp.newPage();
  const lead = await browser.newPage();
  await login(lead, 'lead');
  await login(a, 'emp');
  const input = a.locator('#assistant-input');
  await input.fill('为本人采购一席 ci-seat 用于研发构建');
  await button(a, '保存本轮需求').click();
  await expect(a.locator('.conv-meta')).toContainText('会话版本 1');
  await login(b, 'emp');
  await expect(b.locator('.conv-meta')).toContainText('会话版本 1');
  const otherInput = b.locator('#assistant-input');
  await otherInput.fill('另一标签保留的说明');
  const edit = a.getByLabel('采购方案编辑');
  const form = edit.locator('details.form-fallback');
  if (!await form.evaluate(el => el.open)) await form.locator('summary').click();
  await edit.getByLabel('采购用途', { exact: true }).fill('研发构建');
  await edit.getByLabel('选择商品', { exact: true }).selectOption('ci-seat');
  await edit.getByLabel('确认使用人', { exact: true }).selectOption(['emp']);
  await input.fill('发生异常时保留此输入');
  const keys = [];
  let committed = 0;
  await a.route(`**/conversations/${sid}/proposals`, async route => {
    keys.push(route.request().postDataJSON().proposal_key);
    if (keys.length === 1) return route.fulfill({ status: 503, json: { detail: 'assistant_procurement_preview_unavailable' } });
    if (keys.length === 2) {
      const response = await route.fetch();
      committed = response.status();
      return route.abort('connectionreset');
    }
    return route.continue();
  });
  const generate = button(edit, '取得报价并预演新方案');
  await generate.click();
  await expect(edit.getByRole('alert')).toContainText('重试');
  await expect(a.locator('.conv-meta')).toContainText('会话版本 2');
  await expect(input).toHaveValue('发生异常时保留此输入');
  await generate.click();
  await expect.poll(() => committed, { timeout: 30000 }).toBe(200);
  await expect(generate).toBeEnabled();
  await expect(input).toHaveValue('发生异常时保留此输入');
  await generate.click();
  await expect(button(a, '确认并提交')).toBeEnabled({ timeout: 30000 });
  expect(keys).toHaveLength(3);
  expect(new Set(keys).size).toBe(1);
  await expect(a.locator('.conv-meta')).toContainText('会话版本 3');
  const save = button(b, '保存本轮需求');
  await save.click();
  await expect(save).toBeDisabled();
  await expect(b.getByRole('alert')).toContainText('重新读取');
  await expect(otherInput).toHaveValue('另一标签保留的说明');
  await button(b, '重新读取').click();
  await expect(button(b, '确认并提交')).toBeEnabled();
  await expect(otherInput).toHaveValue('另一标签保留的说明');
  await save.click();
  await expect(b.locator('.conv-meta')).toContainText('会话版本 4');
} finally {
  await browser.close();
}
