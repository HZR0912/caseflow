// Actual Edge, actual page/API, no Playwright response interception.
import { createHash } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';

const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
const { chromium, expect: baseExpect } = require('@playwright/test');
const expect = baseExpect.configure({ timeout: 20000 });
const config = JSON.parse(process.env.CASEFLOW_CLOSEOUT_BROWSER);
const report = { case: config.case, build: config.build, requests: [], sent: [], assets: [], failedRequests: [], errors: [], external: [], result: 'running' };
const base = '/v1/assistant/conversations';
const file = name => path.join(config.output, name);
let browser, page;

function response(method, pathname) {
  return page.waitForResponse(r => r.request().method() === method && pathname.test(new URL(r.url()).pathname), { timeout: 45000 });
}

async function body(pending) {
  const res = await pending;
  expect(res.status(), `${res.request().method()} ${res.url()}: ${await res.text()}`).toBe(200);
  return res.json();
}

async function selectC3(label) {
  const entry = page.getByLabel('直接说要办的事');
  await entry.fill(config.original);
  const routed = response('POST', /^\/v1\/assistant\/routing$/);
  await page.getByRole('button', { name: '发送', exact: true }).click();
  report.routing = await body(routed);
  expect(report.routing.candidates).toEqual(['offboarding', 'onboarding']);
  expect(report.routing.can_scope_choice).toBe(true);
  expect(report.routing.usage.model_calls).toBe(0);
  const choice = page.getByRole('status').filter({ hasText: '先办哪件？' });
  const offboarding = choice.getByRole('button', { name: '离职交接', exact: true });
  await expect(offboarding).toBeEnabled();
  await expect(choice.getByRole('button', { name: '入职资源', exact: true })).toBeEnabled();
  await page.screenshot({ path: file('01-two-choices.png'), fullPage: true });
  const save = response('POST', /\/assistant\/conversations\/[^/]+\/turns$/);
  const run = response('POST', /\/assistant\/conversations\/[^/]+\/runs$/);
  const started = Date.now();
  await choice.getByRole('button', { name: label, exact: true }).click();
  report.turnInput = (await save).request().postDataJSON();
  report.turn = await body(save);
  report.run = await body(run);
  const finished = Date.now();
  const original = page.locator('article.turn.me .say > p').first();
  await expect(original).toHaveText(config.original);
  report.visibleOriginal = await original.innerText();
  expect(report.visibleOriginal).toBe(config.original);
  await original.scrollIntoViewIfNeeded();
  await page.screenshot({ path: file('02-visible-original.png'), fullPage: true });
  expect(report.turnInput.content).toBe(config.original);
  expect(report.turnInput.routing_key).toBe(report.routing.routing_key);
  expect(report.turn.business_clarification).toBeFalsy();
  expect(report.run.status).toBe('completed');
  expect(report.run.mode).toBe('test_model');
  expect(report.run.usage.model_calls).toBe(3);
  expect(report.run.usage.tool_calls).toBe(2);
  return { started, finished, paths: [
    '/v1/assistant/routing', base, new URL((await save).url()).pathname, new URL((await run).url()).pathname,
  ] };
}

async function c3() {
  const { started, finished, paths } = await selectC3('离职交接');
  expect(report.run.result.observations.map(o => o.tool)).toEqual(['people', 'personnel_context']);
  expect(report.run.result.observations[0].items.map(i => i.data.person_id)).toEqual(['emp']);
  report.inventorySnapshotId = report.run.result.observations[1].items[0].data.snapshot_id;
  const draft = report.run.result.decision.personnel_draft;
  expect(draft.operation).toBe('offboarding');
  expect(draft.request.target_person_id).toBe('emp');
  expect(draft.request.text).toBe(config.selected);
  const effective = Date.parse(draft.request.proposed_effective_at);
  expect(effective).toBeGreaterThanOrEqual(started - 2000);
  expect(effective).toBeLessThanOrEqual(finished + 2000);
  expect(JSON.stringify(draft)).not.toMatch(/2027-03-01|other-repo|Trusted peer/);
  const panel = page.getByLabel('人员交接与授权建议');
  await expect(panel).toContainText('离职交接建议 · 人员 emp');
  await expect(panel).toContainText(report.inventorySnapshotId);
  const generate = panel.getByRole('button', { name: '采用查证建议并生成方案', exact: true });
  await expect(generate).toBeEnabled();
  await expect(page.getByLabel('方案区')).toContainText('尚无当前可确认方案');
  await expect(page.getByLabel('查证结果')).toContainText('模型替身验证');
  report.visibleDraft = await panel.innerText();
  await panel.scrollIntoViewIfNeeded();
  await page.screenshot({ path: file('03-visible-draft.png'), fullPage: true });
  await generate.scrollIntoViewIfNeeded();
  await page.screenshot({ path: file('04-draft-not-submitted.png'), fullPage: true });
  expect(report.sent.filter(r => r.method !== 'GET').map(r => r.path)).toEqual(paths);
}

async function readOnboarding(phase, options) {
  const editor = page.getByLabel('入职方案编辑');
  const link = editor.getByLabel('模型建议关联');
  await expect(link).toContainText(report.run.turn_key);
  const original = page.locator('article.turn.me .say > p').first();
  await expect(original).toHaveText(config.original);
  const data = await body(options);
  const person = data.people.find(p => p.person_id === 'hr');
  const summary = editor.locator('details.form-fallback > summary');
  if (!(await summary.evaluate(el => el.parentElement.open))) await summary.click();
  const purpose = editor.getByLabel('入职采购用途');
  await expect(purpose).toBeVisible();
  const generate = editor.getByRole('button', { name: '按此建议生成办理单', exact: true });
  const record = {
    bubble: await original.innerText(),
    purpose: await purpose.inputValue(),
    editorText: await editor.innerText(),
    selectedPeople: await editor.getByLabel('确认入职人员').evaluate(el => [...el.selectedOptions].map(o => o.value)),
    generateEnabled: (await generate.count()) === 1 && await generate.isEnabled(),
    proposed: data.interpretation.proposed,
    person: person && {
      ready: person.ready, changes: person.requested_changes, start: person.employment_start,
      end: person.employment_end, resources: person.resources,
    },
  };
  await expect(page.getByLabel('方案区')).toContainText('尚无当前可确认方案');
  await original.scrollIntoViewIfNeeded();
  await page.screenshot({ path: file(`${phase}-original.png`), fullPage: true });
  await purpose.scrollIntoViewIfNeeded();
  await page.screenshot({ path: file(`${phase}-form.png`), fullPage: true });
  return record;
}

function onboardingOptions() {
  return response('GET', /\/assistant\/conversations\/[^/]+\/onboarding-options$/);
}

async function c3Onboarding() {
  const options = onboardingOptions();
  const { paths } = await selectC3('入职资源');
  const result = report.run.result;
  expect(result.observations.map(o => o.tool)).toEqual(['people', 'templates']);
  expect(result.observations[0].items.map(i => i.data.person_id)).toEqual(['hr']);
  expect(result.observations[1].items.map(i => [i.data.person_id, i.data.repo_id])).toEqual([['hr', config.repoId]]);
  expect(result.decision.candidate.action).toBe('prepare_onboarding');
  report.beforeReload = await readOnboarding('03-first', options);
  const url = page.url();
  const reloadStart = report.sent.length;
  const restoredOptions = onboardingOptions();
  expect((await page.reload()).status()).toBe(200);
  await login();
  await expect(page).toHaveURL(url);
  report.afterReload = await readOnboarding('04-reload', restoredOptions);
  report.reloadRequests = report.sent.slice(reloadStart);
  expect(report.reloadRequests.filter(r => r.method !== 'GET')).toEqual([]);
  expect(report.sent.filter(r => r.method !== 'GET').map(r => r.path)).toEqual(paths);
  expect(report.errors).toEqual([]);
  expect(report.external).toEqual([]);
  for (const [phase, state] of Object.entries({ beforeReload: report.beforeReload, afterReload: report.afterReload })) {
    expect(state.bubble, phase).toBe(config.original);
    expect(state.proposed, phase).toEqual({ start_date: config.startDate, resource_change: config.repoName });
    expect(state.selectedPeople, phase).toEqual(['hr']);
    expect(state.person, phase).toMatchObject({ ready: true, changes: {}, start: config.startDate, end: config.endDate });
    expect(state.person.changes, phase).toEqual({});
    expect(state.person.resources, phase).toContainEqual(expect.objectContaining({
      id: config.repoId, name: config.repoName, kind: 'repos',
    }));
    expect(state.editorText, phase).toContain(config.startDate);
    expect(state.editorText, phase).toContain(`代码仓库：${config.repoName}`);
    expect(state.generateEnabled, phase).toBe(true);
  }
  const contaminated = ['beforeReload', 'afterReload'].filter(phase => {
    const state = report[phase];
    return [config.foreignDate, config.foreignRepo, 'Trusted emp'].some(value =>
      state.purpose.includes(value) || state.editorText.includes(value));
  });
  expect(contaminated, 'onboarding editor/purpose imported the unselected offboarding clause').toEqual([]);
  expect(report.beforeReload.purpose).toBe(config.selected);
  expect(report.afterReload.purpose).toBe(config.selected);
}

async function c6(unfinished) {
  report.unfinished = await body(unfinished);
  expect(report.unfinished.items).toHaveLength(1);
  const item = report.unfinished.items[0];
  expect(item.case).toBe('returned_unverified');
  expect(item.request_ref).toEqual({ kind: 'approval', id: config.originalId });
  expect(item).not.toHaveProperty('correction_id');
  expect(item).not.toHaveProperty('retained_count');
  const card = page.getByLabel('未办完申请');
  await expect(card).toContainText('已退回补正，暂时无法核验续办来源。');
  await expect(card).not.toContainText('需要先由该关口的审批人退回补正');
  await expect(page.getByRole('button', { name: '接着办剩余部分', exact: true })).toHaveCount(0);
  const link = card.getByRole('link', { name: '去原申请核对', exact: true });
  const href = `#/workspace/requests/${config.originalId}`;
  expect(item.href).toBe(href);
  await expect(link).toHaveAttribute('href', href);
  report.visibleGuidance = await card.innerText();
  expect(JSON.stringify(report.unfinished) + report.visibleGuidance).not.toContain(config.correctionId);
  await page.screenshot({ path: file('01-return-guidance.png'), fullPage: true });
  const detail = response('GET', new RegExp(`^/v1/approval-requests/${config.originalId}$`));
  await link.click();
  const original = await body(detail);
  expect(original.id).toBe(config.originalId);
  await expect(page).toHaveURL(url => url.hash === href);
  await expect(page.getByRole('heading', { name: '申请内容', exact: true })).toBeVisible();
  await expect(page.getByText('无法打开申请详情', { exact: true })).toHaveCount(0);
  report.original = { id: original.id, status: original.status, hash: new URL(page.url()).hash };
  await page.screenshot({ path: file('02-original-request.png'), fullPage: true });
  expect(report.requests.filter(r => r.method !== 'GET')).toEqual([]);
}

async function login() {
  await page.locator('#credential').fill(config.actor);
  await page.locator('.login-submit').click();
}

try {
  browser = await chromium.launch({
    headless: true,
    channel: process.platform === 'win32' ? 'msedge' : undefined,
    args: ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'],
  });
  report.browserVersion = browser.version();
  page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.on('pageerror', err => report.errors.push(String(err)));
  page.on('request', req => {
    const url = new URL(req.url());
    if (['http:', 'https:'].includes(url.protocol) && url.origin !== config.baseUrl) report.external.push(url.origin);
    if (url.pathname.startsWith('/v1/')) report.sent.push({ path: url.pathname, method: req.method() });
  });
  page.on('response', res => {
    const pathname = new URL(res.url()).pathname;
    if (pathname.startsWith('/v1/')) report.requests.push({ path: pathname, method: res.request().method(), status: res.status() });
    if (pathname.startsWith('/approval-assets/')) report.assets.push({ path: pathname, status: res.status() });
  });
  page.on('requestfailed', req => report.failedRequests.push({ path: new URL(req.url()).pathname, error: req.failure()?.errorText }));
  const pending = config.sid ? response('GET', new RegExp(`^${base}/${config.sid}/unfinished$`)) : null;
  const entry = page.waitForResponse(r => new URL(r.url()).pathname === config.bundle.path);
  const html = await page.goto(`${config.baseUrl}/approvals#/assistant${config.sid ? '/' + config.sid : ''}`);
  expect(html.status()).toBe(200);
  const bundle = await entry;
  expect(bundle.status()).toBe(200);
  report.bundle = { path: config.bundle.path, sha256: createHash('sha256').update(await bundle.body()).digest('hex') };
  expect(report.bundle).toEqual(config.bundle);
  await login();
  if (config.case === 'c3') await c3();
  else if (config.case === 'c3-onboarding') await c3Onboarding();
  else await c6(pending);
  expect(report.errors).toEqual([]);
  expect(report.external).toEqual([]);
  report.result = 'passed';
} catch (err) {
  report.result = 'failed';
  report.failure = String(err);
  if (page) {
    report.visibleBody = await page.locator('body').innerText().catch(() => '');
    await page.screenshot({ path: file('failure.png'), fullPage: true }).catch(() => {});
  }
  throw err;
} finally {
  await writeFile(file('browser.json'), JSON.stringify(report, null, 2));
  await browser?.close();
}
