// Real browser and loopback APIs only. Synthetic identities are seeded by pytest.
import { createRequire } from 'node:module';
import { writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import path from 'node:path';

const require = createRequire(path.resolve('apps/web/package.json'));
const { chromium, expect } = require('@playwright/test');
const { origin, output, case: scenario, session, ids } = JSON.parse(process.env.CASEFLOW_BATCH1_BROWSER);
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw new Error('Loopback only');
const report = { result: 'failed', scenario, stage: 'launch', calls: [], page_errors: [] };
const requests = [];
const submitPath = '/v1/procurement/requests';
const desk = '/approvals#/workspace/procurement';
const assistant = '/approvals#/assistant';
const workspaceBase = '/v1/assistant/conversations/';
const button = (page, name) => page.getByRole('button', { name, exact: true });
const pathname = (r) => new URL(r.url()).pathname;
const post = (p) => (r) => pathname(r) === p && r.request().method() === 'POST';
const get = (p) => (r) => pathname(r) === p && r.request().method() === 'GET';
const put = (p) => (r) => pathname(r) === p && r.request().method() === 'PUT';
const purchasePosts = () => requests.filter(r => r.method() === 'POST' &&
  (pathname(r) === submitPath || pathname(r).endsWith('/procurement-workspace/submit')));
const formalQuoteCalls = () => requests.filter(r => r.method() === 'POST' &&
  pathname(r).endsWith('/quote')).length;
let browser, context, page;

function captureNetwork(tab, label) {
  tab.setDefaultTimeout(8000);
  tab.on('pageerror', error => report.page_errors.push(String(error)));
  tab.on('request', request => requests.push(request));
  tab.on('response', response => {
    const url = pathname(response);
    if (url.startsWith('/v1/')) report.calls.push({
      tab: label, method: response.request().method(), path: url, status: response.status(),
    });
  });
}

async function login(route, tab = page) {
  if (route) await tab.goto(new URL(route, origin).href);
  await tab.locator('#credential').fill('emp');
  const caps = tab.waitForResponse(get('/v1/workspace/capabilities'));
  await button(tab, '进入工作台').click();
  const loaded = await caps;
  expect(loaded.status()).toBe(200);
  expect((await loaded.json()).can_request_procurement).toBe(true);
}

async function mobileScreenshot(filename, target, tab = page) {
  const desktop = tab.viewportSize();
  const viewport = { width: 390, height: 844 };
  await tab.setViewportSize(viewport);
  try {
    await target.scrollIntoViewIfNeeded();
    await expect(target).toBeInViewport({ ratio: 1 });
    await tab.screenshot({ path: path.join(output, filename) });
    report.mobile_screenshots ??= [];
    report.mobile_screenshots.push({ filename, viewport });
  } finally {
    await tab.setViewportSize(desktop);
  }
}

async function entry(text) {
  const input = page.getByRole('textbox', { name: /采购咨询或办理|直接说要办的事/ });
  await input.fill(text);
  await button(page, '发送').click();
}

async function ask(text, endpoint, expectedStatus) {
  const pending = page.waitForResponse(post(endpoint));
  await entry(text);
  const response = await pending;
  expect(response.status()).toBe(200);
  const value = await response.json();
  report.answers ??= [];
  report.answers.push(value);
  expect(value.status).toBe(expectedStatus);
  return value;
}

async function api(url, { actor = 'emp', method = 'GET', key, body } = {}) {
  // Execute over the same real HTTP origin, independently of the UI action under test.
  return page.evaluate(async ({ url, actor, method, key, body }) => {
    const headers = { Authorization: `Bearer ${actor}` };
    if (key) headers['Idempotency-Key'] = key;
    if (body) headers['Content-Type'] = 'application/json';
    const response = await fetch(url, { method, headers, body });
    return { status: response.status, value: await response.json() };
  }, { url, actor, method, key, body });
}

async function currentRequests() {
  const result = await api(submitPath);
  expect(result.status).toBe(200);
  return result.value.items;
}

async function workbench({ fromAssistant }) {
  const purpose = fromAssistant ? '研发构建' : 'T11 确认与查找验收';
  report.purpose = purpose;
  let workspace;
  if (fromAssistant) {
    report.stage = 'request-buy-three-in-assistant';
    await ask(`请现在先买 3 席 ci-seat 用于${purpose}，人员下周再定，本次预算最多 200 元。`, '/v1/assistant/procurement-intake', 'ready');
    const draft = page.getByRole('region', { name: '已保存采购草稿' });
    await expect(draft).toContainText(/ci-seat\s+3\s+席.*待指定\s+3\s+人/);
    const sid = new URL(page.url()).hash.split('/').at(-1);
    expect(sid).toMatch(/^[0-9a-f-]{36}$/);
    workspace = workspaceBase + sid + '/procurement-workspace';
    const saved = await api(workspace);
    report.assistant_workspace = saved;
    expect(saved.status).toBe(200);
    expect(saved.value.draft.assignment_intent).toBe('buy_then_assign');
    expect(saved.value.draft.budget_cents).toBe(20000);
    expect(saved.value.request_ref).toBeNull();
    await button(draft, '去采购工作台').click();
  }

  report.stage = 'workbench-prefill-and-quote';
  const panel = page.locator('.procurement-panel');
  const purposeField = panel.getByLabel('用途', { exact: true });
  const line = panel.locator('fieldset').first();
  const product = line.getByLabel('商品', { exact: true });
  const quantity = line.getByLabel('数量', { exact: true });
  const people = line.getByLabel('使用人', { exact: true });
  if (!fromAssistant) {
    await purposeField.fill(purpose);
    await product.selectOption('ci-seat');
    await quantity.fill('3');
  } else {
    const draft = panel.getByRole('region', { name: '对话采购草稿' });
    await expect(draft).toContainText('先买后分配');
    await expect(draft).toContainText(/本次预算上限.*200\.00/);
  }
  await expect(purposeField).toHaveValue(purpose);
  await expect(product).toHaveValue('ci-seat');
  await expect(quantity).toHaveValue('3');
  await expect(people).toHaveValues([]);
  expect(await currentRequests()).toEqual([]);
  const quotes = () => requests.filter(r => r.method() === 'POST' &&
    ['/v1/procurement/quote', `${workspace}/quote`].includes(pathname(r)));
  expect(quotes()).toHaveLength(0);
  const confirm = button(panel, '确认报价并提交');
  await expect(confirm).toBeDisabled();

  if (scenario === 'workspace-two-tabs') {
    const initial = report.assistant_workspace.value;
    const stale = await context.newPage();
    captureNetwork(stale, 'stale');
    report.stage = 'two-tabs-read-the-same-draft';
    const opened = stale.waitForResponse(get(workspace));
    await login(page.url(), stale);
    const loaded = await opened;
    expect(loaded.status()).toBe(200);
    expect(await loaded.json()).toEqual(initial);
    const stalePanel = stale.locator('.procurement-panel');
    const staleQuantity = stalePanel.locator('fieldset').first().getByLabel('数量', { exact: true });
    const staleSave = button(stalePanel, '保存并返回');
    await expect(staleQuantity).toHaveValue('3');
    await staleQuantity.fill('5');

    report.stage = 'first-tab-save-four';
    const saved = page.waitForResponse(put(workspace));
    await quantity.fill('4');
    await button(panel, '保存并返回').click();
    const winner = await saved;
    expect(winner.status()).toBe(200);
    const current = await winner.json();
    expect(current.version).toBe(initial.version + 1);
    expect(current.draft).toEqual({
      ...initial.draft, lines: [{ ...initial.draft.lines[0], quantity: 4 }],
    });
    expect(current.request_ref).toBeNull();
    await expect(page.getByRole('region', { name: '已保存采购草稿' })).toContainText(/ci-seat\s+4\s+席/);

    report.stage = 'stale-tab-conflict-and-refresh';
    const rejected = stale.waitForResponse(put(workspace));
    await staleSave.click();
    const conflict = await rejected;
    expect(conflict.status()).toBe(409);
    expect(conflict.request().postDataJSON()).toMatchObject({
      expected_version: initial.version,
      draft: { lines: [{ item_id: 'ci-seat', quantity: 5, assignee_ids: [] }] },
    });
    expect(await conflict.json()).toMatchObject({ current_version: current.version });
    await expect(stalePanel.getByRole('alert')).toContainText(/核对最新版本/);
    await expect(staleQuantity).toHaveValue('5');
    await expect(staleQuantity).toBeDisabled();
    await expect(staleSave).toBeDisabled();
    await expect(button(stalePanel, '获取可信报价')).toBeDisabled();
    await expect(button(stalePanel, '确认报价并提交')).toBeDisabled();
    await stale.screenshot({ path: path.join(output, '01-stale-tab-conflict.png') });
    await mobileScreenshot('01-stale-tab-conflict-mobile-390.png', staleQuantity, stale);
    const refresh = stale.waitForResponse(get(workspace));
    await button(stalePanel, '刷新并核对').click();
    const refreshed = await refresh;
    expect(refreshed.status()).toBe(200);
    expect(await refreshed.json()).toEqual(current);
    await expect(staleQuantity).toHaveValue('4');
    await expect(staleSave).toBeEnabled();
    expect(requests.filter(r => r.method() === 'PUT' && pathname(r) === workspace)).toHaveLength(2);
    expect(await currentRequests()).toEqual([]);
    expect(purchasePosts()).toHaveLength(0);
    expect(quotes()).toHaveLength(0);
    report.draft_versions = { initial: initial.version, current: current.version, winning_quantity: 4 };
    return;
  }

  if (scenario === 'workspace-save-discard') {
    const saved = async () => {
      const response = await api(workspace);
      expect(response.status).toBe(200);
      return response.value;
    };
    const initial = await saved();
    expect(initial.draft.lines).toEqual([{ item_id: 'ci-seat', quantity: 3, assignee_ids: [] }]);
    const draft = page.getByRole('region', { name: '已保存采购草稿' });
    report.stage = 'discard-unsaved-four';
    await quantity.fill('4');
    await button(panel, '放弃修改并返回').click();
    await expect(draft).toContainText(/ci-seat\s+3\s+席/);
    expect(await saved()).toEqual(initial);
    await button(draft, '去采购工作台').click();
    await expect(quantity).toHaveValue('3');
    report.stage = 'save-four-to-original-draft';
    await quantity.fill('4');
    await button(panel, '保存并返回').click();
    await expect(draft).toContainText(/ci-seat\s+4\s+席/);
    const updated = await saved();
    expect(updated.version).toBeGreaterThan(initial.version);
    expect(updated.draft).toEqual({
      ...initial.draft, lines: [{ ...initial.draft.lines[0], quantity: 4 }],
    });
    expect(updated.request_ref).toBeNull();
    expect(await currentRequests()).toEqual([]);
    expect(purchasePosts()).toHaveLength(0);
    expect(quotes()).toHaveLength(0);
    await page.screenshot({ path: path.join(output, '01-saved-four.png') });
    await mobileScreenshot('01-saved-four-mobile-390.png', draft);
    return;
  }

  const quotePath = fromAssistant ? workspace + '/quote' : '/v1/procurement/quote';
  const quote = page.waitForResponse(post(quotePath));
  const inventory = fromAssistant ? null : page.waitForResponse(get('/v1/procurement/available-licenses'));
  await button(panel, '获取可信报价').click();
  if (inventory) expect((await inventory).status()).toBe(200);
  const quoted = await quote;
  expect(quoted.status()).toBe(200);
  const { total_cents, quantity: quotedQuantity, item_id, valid_until, quote: signedQuote } = await quoted.json();
  expect({ total_cents, quotedQuantity, item_id }).toEqual({
    total_cents: 16500, quotedQuantity: 3, item_id: 'ci-seat',
  });
  expect(valid_until).toBeTruthy();
  await expect(panel.getByText(/^整单应付\s/)).toContainText('165.00');
  expect(purchasePosts()).toHaveLength(0);
  expect(await currentRequests()).toEqual([]);
  await page.screenshot({ path: path.join(output, '01-before-confirm.png') });
  await mobileScreenshot('01-before-confirm-mobile-390.png', confirm);

  report.stage = 'active-submit';
  await expect(confirm).toBeEnabled();
  const submitted = page.waitForResponse(post(fromAssistant ? workspace + '/submit' : submitPath));
  await confirm.click();
  const response = await submitted;
  expect(response.status()).toBe(200);
  const created = await response.json();
  const original = fromAssistant ? created.request_ref : created;
  expect(original.id).toBeTruthy();
  report.request_id = original.id;
  if (fromAssistant) expect(original.kind).toBe('approval');
  const persisted = await api(`/v1/approval-requests/${original.id}`);
  expect(persisted.status).toBe(200);
  expect(persisted.value.status).toBe('awaiting_approval');
  const posted = response.request();
  const key = posted.headers()['idempotency-key'];
  const raw = posted.postData();
  const body = posted.postDataJSON();
  const confirmedDemand = fromAssistant ? body.draft : body;
  expect(confirmedDemand.purpose).toBe(purpose);
  if (fromAssistant) {
    expect(confirmedDemand.assignment_intent).toBe('buy_then_assign');
    expect(confirmedDemand.budget_cents).toBe(20000);
  }
  expect(body.expected_total_cents).toBe(16500);
  expect(confirmedDemand.lines.map(({ item_id, quantity, assignee_ids }) => ({ item_id, quantity, assignee_ids })))
    .toEqual([{ item_id: 'ci-seat', quantity: 3, assignee_ids: [] }]);
  expect(purchasePosts()).toHaveLength(1);
  expect(key).toBeTruthy();
  expect(raw).toBeTruthy();
  report.confirmation_sha256 = createHash('sha256').update(raw).digest('hex');
  const detail = panel.getByRole('heading', { name: `申请 ${original.id}`, exact: true });
  await expect(detail).toBeVisible();

  report.stage = 'refresh-and-find-same-number';
  await page.reload();
  await login();
  if (fromAssistant) {
    const link = panel.getByRole('region', { name: '对话采购草稿' });
    await expect(link).toContainText(original.id);
  } else {
    const row = panel.getByRole('button', { name: new RegExp(purpose) });
    await expect(row).toHaveCount(1);
    await row.click();
  }
  await expect(detail).toBeVisible();
  expect((await currentRequests()).map(r => r.id)).toEqual([original.id]);
  expect(purchasePosts()).toHaveLength(1);

  if (!fromAssistant) {
    report.stage = 't11-lookup-replay-conflict';
    const attempt = '/v1/procurement/attempts/' + encodeURIComponent(key);
    const lookup = page.waitForResponse(get(attempt));
    await button(panel, '恢复原操作').click();
    expect((await lookup).status()).toBe(200);
    expect((await (await lookup).json()).id).toBe(original.id);
    await expect(detail).toBeVisible();
    expect(purchasePosts()).toHaveLength(1);
    const alien = await api(attempt, { actor: 'peer' });
    expect(alien).toEqual({ status: 404, value: { detail: 'procurement_attempt_not_committed' } });
    const replay = await api(submitPath, { method: 'POST', key, body: raw });
    expect(replay.status).toBe(200);
    expect(replay.value.id).toBe(original.id);
    expect(replay.value.plan_hash).toBe(original.plan_hash);
    expect(replay.value.status).toBe('awaiting_approval');
    const changed = await api(submitPath, {
      method: 'POST', key, body: JSON.stringify({ ...body, purpose: '不同确认内容' }),
    });
    expect(changed).toEqual({ status: 409, value: { detail: 'creation_key_payload_mismatch' } });
    expect((await currentRequests()).map(r => r.id)).toEqual([original.id]);
    const [first, same, conflict] = purchasePosts();
    expect(purchasePosts()).toHaveLength(3);
    expect([same, conflict].map(r => r.headers()['idempotency-key'])).toEqual([key, key]);
    expect(same.postData()).toBe(first.postData());
    report.lookup_statuses = [200, alien.status, replay.status, changed.status];
  }
  await page.screenshot({ path: path.join(output, '02-after-refresh.png') });
  await mobileScreenshot('02-after-refresh-mobile-390.png', detail);
  if (fromAssistant) {
    report.stage = 'return-to-original-conversation';
    await button(panel, '返回原会话').click();
    const originalLink = page.locator(`a[href="#/workspace/requests/${original.id}"]`).first();
    await expect(originalLink).toBeVisible();
    expect(purchasePosts()).toHaveLength(1);
    if (scenario === 't12-separate') {
      const oldUrl = page.url();
      await page.getByRole('textbox', { name: '描述需求' }).fill('另外申请 1 席');
      await button(page, '发送并查证').click();
      await expect(page).not.toHaveURL(oldUrl);
      const separate = page.getByRole('region', { name: '已保存采购草稿' });
      await expect(separate).toContainText(/ci-seat\s+1\s+席/);
      await expect(separate).not.toContainText(original.id);
      expect((await currentRequests()).map(r => r.id)).toEqual([original.id]);
      const after = await api(`/v1/approval-requests/${original.id}`);
      expect(after.value.snapshot.procurement.quotes[0].quantity).toBe(3);
      expect(after.value.plan_hash).toBe(persisted.value.plan_hash);
      await page.screenshot({ path: path.join(output, '03-t12-separate-draft.png') });
      await mobileScreenshot('03-t12-separate-draft-mobile-390.png', separate);
      return;
    }
    if (scenario === 't12-replaced') {
      const replacement = await api(`${submitPath}/${original.id}/revise`, {
        actor: 'emp', method: 'POST', key: 'explicit-employee-revision',
        body: JSON.stringify({purpose, text: '已确认原申请的用途修订', expected_total_cents: 16500,
          lines: [{item_id: 'ci-seat', quantity: 3, quote: signedQuote}]}),
      });
      expect(replacement.status, JSON.stringify(replacement.value)).toBe(200);
      const before = await api(`/v1/approval-requests/${original.id}`);
      const ids = (await currentRequests()).map(r => r.id).sort();
      expect(ids).toEqual([original.id, replacement.value.id].sort());
      await page.getByRole('textbox', { name: '描述需求' }).fill('请把原申请从 3 席改成 4 席');
      await button(page, '发送并查证').click();
      await expect(page.getByText(/原申请已被.*修订.*替代/)).toBeVisible();
      await expect(page.getByRole('region', { name: '采购修订草稿' })).toHaveCount(0);
      expect((await currentRequests()).map(r => r.id).sort()).toEqual(ids);
      const after = await api(`/v1/approval-requests/${original.id}`);
      expect(after.value.status).toBe(before.value.status);
      expect(after.value.plan_hash).toBe(before.value.plan_hash);
      await page.screenshot({ path: path.join(output, '03-t12-replaced-blocked.png') });
      await mobileScreenshot(
        '03-t12-replaced-blocked-mobile-390.png',
        page.getByText(/原申请已被.*修订.*替代/).first(),
      );
      return;
    }
    if (scenario === 't12-revision') {
      report.stage = 'prepare-linked-revision';
      await page.getByRole('textbox', { name: '描述需求' }).fill('改成 4 席');
      await button(page, '发送并查证').click();
      const draft = page.getByRole('region', { name: '采购修订草稿' });
      await expect(draft).toContainText(original.id);
      await expect(draft).toContainText(/目标总数\s*4\s*席/);
      await expect(page.getByLabel('席位数量', { exact: true })).toHaveValue('4');
      await expect(page.getByRole('combobox', { name: '选择商品' })).toHaveValue('ci-seat');
      const after = await api(`/v1/approval-requests/${original.id}`);
      expect(after.status).toBe(200);
      expect(after.value.status).toBe('awaiting_approval');
      expect(after.value.current_gate).toBe(persisted.value.current_gate);
      expect(after.value.plan_hash).toBe(persisted.value.plan_hash);
      expect(after.value.snapshot.procurement.quotes[0].quantity).toBe(3);
      expect((await currentRequests()).map(r => r.id)).toEqual([original.id]);
      await page.screenshot({ path: path.join(output, '03-t12-revision-draft.png') });
      await mobileScreenshot('03-t12-revision-draft-mobile-390.png', draft);
      return;
    }
    report.stage = 'workspace-lookup-replay-conflict';
    const lookup = await api(workspace);
    expect(lookup.status).toBe(200);
    expect(lookup.value.request_ref).toEqual(original);
    const lookupAttempt = await api(workspace + '/submit/lookup', { method: 'POST', key, body: raw });
    expect(lookupAttempt).toEqual(lookup);
    const replay = await api(workspace + '/submit', { method: 'POST', key, body: raw });
    expect(replay).toEqual(lookup);
    const changed = await api(workspace + '/submit', {
      method: 'POST', key, body: JSON.stringify({ ...body, draft: { ...body.draft, purpose: '不同确认内容' } }),
    });
    expect(changed).toEqual({ status: 409, value: {
      detail: 'assistant_procurement_workspace_submit_key_conflict',
      current_version: lookup.value.version,
      current_revision: null,
      recovery: {
        action: 'reload_current_version',
        never_replace_idempotency_key: true,
        current_version: lookup.value.version,
        current_revision: null,
      },
    } });
    expect((await currentRequests()).map(r => r.id)).toEqual([original.id]);
    expect(purchasePosts()).toHaveLength(3);
    expect(purchasePosts().map(r => r.headers()['idempotency-key'])).toEqual([key, key, key]);
    expect(purchasePosts()[1].postData()).toBe(raw);
    report.lookup_statuses = [lookup.status, lookupAttempt.status, replay.status, changed.status];
  }
}

async function consult() {
  const status = page.locator('.start [role=status]');
  const inquiry = '/v1/assistant/inquiries';
  const intake = '/v1/assistant/procurement-intake';
  report.stage = scenario;
  if (scenario === 'price-followup') {
    const first = await ask('ci-seat 这个多少钱？只问价，不买。', inquiry, 'found');
    expect(first.item.item_id).toBe('ci-seat');
    expect(first.estimate_cents).toBe(5500);
    await expect(status).toContainText(/目录单价.*55\.00|目录单价.*55\s*元/);
    const second = await ask('那两席呢？', inquiry, 'found');
    expect(second.item.item_id).toBe('ci-seat');
    expect(second.quantity).toBe(2);
    expect(second.estimate_cents).toBe(11000);
    await expect(status).toContainText(/估算.*110\.00|估算.*110\s*元/);
  } else if (scenario === 'price-empty-incomplete') {
    await ask('no-such-seat 多少钱？', inquiry, 'empty');
    await expect(status).toContainText(/没.*匹配.*商品|未找.*商品/);
    await ask('ci-seat 大概两三席多少钱？', inquiry, 'incomplete');
    await expect(status).toContainText(/不完整|补充.*数量/);
  } else if (scenario === 'price-unavailable') {
    await ask('ci-seat 多少钱？', inquiry, 'unavailable');
    await expect(status).toContainText(/不可用|无法查询|查证失败|检索失败/);
    await expect(status).not.toContainText(/没有查到匹配/);
  } else if (scenario === 'inventory') {
    await ask('请查询 ci-seat 有没有可复用的空席，不办理。', inquiry, 'empty');
    await expect(status).toContainText(/没有.*(?:可复用|可分配|空席)|查无.*席|0\s*席/);
  } else if (scenario === 'policy') {
    const found = await ask('采购金额分级的制度原文是什么？', inquiry, 'found');
    expect(found.items.length).toBeGreaterThan(0);
    expect(found.items.every(item => item.chunk_id && item.version && item.quote)).toBe(true);
    await expect(status).toContainText(/5,?000|5000/);
    const empty = await ask('请查采购制度：量子地莓雾哈法。', inquiry, 'empty');
    expect(empty.items ?? []).toEqual([]);
    await expect(status).toContainText(/没有.*(?:制度|条文)|未找到.*(?:制度|条文)/);
    await expect(status).not.toContainText(/5,?000|5000/);
  } else if (scenario === 'conditional-no-stock') {
    const result = await ask('ci-seat 有空席就给我办一席，没有就算了。', intake, 'condition_not_met');
    expect(result.inventory).toEqual({ available: 0, required: 1 });
    await expect(status).toContainText(/没有.*(?:可复用|空席)|条件.*不成立|可复用席位不足.*未开始/);
  } else if (scenario === 'conditional-unavailable') {
    await ask('ci-seat 有空席就给我办一席，没有就算了。', intake, 'unavailable');
    await expect(status).toContainText(/无法核实.*库存|查证失败|库存.*不可用/);
    await expect(status).not.toContainText(/可复用席位不足/);
  } else if (scenario === 'ack-only') {
    await entry('好');
    await expect(status).toContainText(/明确.*采购需求|单独确认不会/);
  } else if (scenario === 'negative-intent') {
    for (const text of ['我没有要申请购买 ci-seat 3 席。', '不用帮我买两席 ci-seat']) {
      const result = await ask(text, intake, 'not_handled');
      expect(result.intent).toBe('none');
      await expect(status).toContainText('请明确要办理的采购需求');
      await expect(page.getByRole('region', { name: '已保存采购草稿' })).toHaveCount(0);
    }
  } else {
    throw new Error(`Unknown scenario: ${scenario}`);
  }
  expect(await currentRequests()).toEqual([]);
  expect(purchasePosts()).toHaveLength(0);
  expect(requests.filter(r => r.method() === 'POST').map(pathname)).not.toContain('/v1/procurement/quote');
  await page.screenshot({ path: path.join(output, '01-read-only.png') });
  await mobileScreenshot('01-read-only-mobile-390.png', status);
}

try {
  browser = await chromium.launch({
    channel: process.platform === 'win32' ? 'msedge' : undefined,
    args: ['--disable-background-networking'],
  });
  context = await browser.newContext({ serviceWorkers: 'block' });
  // Allow all local requests to run unmodified; never open an external URL.
  await context.route('**/*', route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort());
  page = await context.newPage();
  captureNetwork(page, 'primary');
  report.stage = 'login';
  await login(scenario === 't11' ? desk : assistant);
  if (scenario === 't12-linked') {
    await page.goto(new URL(`${assistant}/${session}`, origin).href);
    const originalUrl = page.url();
    const input = page.getByRole('textbox', { name: '描述需求' });
    await input.fill('改成 4 席');
    await button(page, '发送并查证').click();
    const clarification = page.getByText(/按编号选择要修订的申请/);
    await expect(clarification).toContainText(`${ids[0]} 已被 ${ids[1]} 替代`);
    await expect(page.getByRole('region', {name: '采购修订草稿'})).toHaveCount(0);
    await page.screenshot({path: path.join(output, 'linked-choose-request.png')});
    await input.fill('另外申请 1 席');
    await button(page, '发送并查证').click();
    await expect(page).not.toHaveURL(originalUrl);
    const separate = page.getByRole('region', {name: '已保存采购草稿'});
    await expect(separate).toContainText(/ci-seat\s+1\s+席/);
    await mobileScreenshot('linked-separate-mobile.png', separate);
  } else if (['t11', 'assistant-to-workbench', 'workspace-save-discard', 'workspace-two-tabs', 't12-revision', 't12-replaced', 't12-separate'].includes(scenario)) {
    await workbench({ fromAssistant: scenario !== 't11' });
  } else {
    await consult();
  }
  expect(report.page_errors).toEqual([]);
  report.result = 'passed';
} catch (error) {
  report.error = String(error);
  process.exitCode = 1;
  if (page) {
    report.path = new URL(page.url()).hash;
    await page.screenshot({ path: path.join(output, 'failure.png'), timeout: 3000 }).catch(() => {});
  }
  console.error(error);
} finally {
  report.posts = requests.filter(r => r.method() === 'POST').map(pathname);
  report.verification_calls = { formal_quotes: formalQuoteCalls() };
  await writeFile(path.join(output, 'browser.json'), JSON.stringify(report, null, 2) + '\n');
  await browser?.close();
}
