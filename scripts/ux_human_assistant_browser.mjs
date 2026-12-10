// U7: real visible UI actions, read-only observations, and deliberately lost responses.
import { createHash, randomUUID } from 'node:crypto';
import { access, readFile, rename, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
const { chromium, expect: baseExpect } = createRequire(new URL('../apps/web/package.json', import.meta.url))('@playwright/test');
const cfg = JSON.parse(process.env.CASEFLOW_UX_BROWSER);
const expect = baseExpect.configure({ timeout: 7500 });
const report = { case: cfg.case, mode: cfg.live ? 'live_guarded' : 'deterministic', network: [], steps: [], navigations: [], passed: false };
const responses = [];
const BASE = '/v1/assistant/conversations';
const ids = /\b(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|[a-f0-9]{24,}|(?:ord|seat|refund)_[a-z0-9]{8,})\b/gi;
const english = /\b(?!(?:employee|manager|senior_manager|finance|hr)_\d{2}\b)[a-z][a-z0-9]*_[a-z0-9_]+\b|Failed to fetch|Response lost|NetworkError|Load failed|lines\s*[:：]|\bHTTP\s*[45]\d\d\b/i;
const falseConflict = /(?:会话|服务端)版本(?:为|是|：|:)?\s*0\s*[，,。]?\s*请重新读取/;
const sha = value => createHash('sha256').update(value).digest('hex');
const alias = value => '编号-' + sha(value.toLowerCase()).slice(0, 12);
const safe = value => value.replace(ids, alias);
const pathname = object => new URL(object.url()).pathname;
const visible = (p, name) => p.getByRole('button', { name, exact: typeof name === 'string' });
const region = (p, name) => p.getByRole('region', { name, exact: true });
const box = p => p.locator('#assistant-input');
const role = new Map();
let browser, page, step = 'launch', permission = null, violation = false, modelTarget = null, checkpoint = 0;
let ref, anchor;
const stamped = new WeakMap();
const write = (name, data) => writeFile(path.join(cfg.out, name), JSON.stringify(data, null, 2) + '\n');
const checkout = name => path.join(cfg.out, name);
const location = p => new URL(p.url()).hash;
const conversationPath = p => BASE + '/' + location(p).split('/').at(-1);
const onAssistant = p => /^#\/assistant(?:\/[^/]+)?$/.test(location(p));
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

async function wire(context) {
  if (cfg.live) await context.route('**/v1/assistant/**', async route => {
    const req = route.request();
    if (req.method() !== 'POST') return route.continue();
    const parent = randomUUID().replaceAll('-', '');
    const target = modelTarget;
    const expected_model = target?.path === pathname(req) ? target.touch : undefined;
    if (expected_model) modelTarget = null;
    stamped.set(req, { parent_trace: parent, expected_model });
    return route.continue({ headers: { ...req.headers(), 'x-caseflow-trace-id': parent } });
  });
}
function attach(p, actor, departure = null) {
  role.set(p, actor);
  p.setDefaultTimeout(cfg.live ? 90000 : 10000);
  p.on('framenavigated', frame => {
    if (frame !== p.mainFrame() || frame.url() === 'about:blank') return;
    const url = new URL(frame.url());
    if (url.origin !== cfg.origin || (!onAssistant(p) && !departure)) violation = true;
    report.navigations.push({ url: safe(url.origin + url.pathname + url.hash), actor,
      reason: departure ?? '助手会话' });
  });
  p.on('response', r => {
    if (!pathname(r).startsWith('/v1/')) return;
    const request = r.request();
    const correlation = stamped.get(request);
    const key = request.headers()['idempotency-key'];
    const logged = { step, method: request.method(), path: safe(pathname(r)), status: r.status(),
      key_digest: key ? sha(key).slice(0, 12) : undefined, ...correlation };
    responses.push({ response: r, page: p });
    report.network.push(logged);
  });
}
async function newPage(actor = 'manager_01', departure = null) {
  const context = await browser.newContext({ viewport: { width: 1536, height: 1100 }, serviceWorkers: 'block' });
  await wire(context);
  const p = await context.newPage();
  attach(p, actor, departure);
  return p;
}
async function authenticate(p) {
  const field = p.locator('#credential');
  if (await field.isVisible()) {
    await field.fill(cfg.tokens[role.get(p)]);
    await visible(p, '进入工作台').click();
    await expect(field).toBeHidden();
  }
}
async function open(p, hash = '#/assistant') {
  const shell = await p.goto(cfg.origin + '/approvals' + hash);
  expect(shell.status()).toBe(200);
  expect(sha(await shell.body())).toBe(cfg.index);
  await authenticate(p);
}
async function snapshot(p, name) {
  const mask = [p.locator('#credential,input[type=password]'), p.getByText(ids), p.locator('.sess .num')];
  // Mask any literal fixture credential if product UI ever exposes one unexpectedly.
  for (const secret of Object.values(cfg.tokens)) mask.push(p.getByText(secret, { exact: false }));
  await p.screenshot({ path: checkout(name + '.png'), mask, animations: 'disabled', timeout: 10000 });
}
async function noLeaks(p, allowConflict = false) {
  const texts = await p.locator('[role="alert"]:visible,[role="status"]:visible,button + .suggest-note:visible').allTextContents();
  for (const text of texts) {
    if (english.test(text)) throw new Error('visible_untranslated_error');
    if (!allowConflict && falseConflict.test(text)) throw new Error('false_version_zero_lock');
  }
  expect(violation).toBe(false);
  const allow = onAssistant(p) || (permission && /^#\/workspace\/(?:requests|procurement)/.test(location(p)));
  expect(Boolean(allow)).toBe(true);
}
async function button(p, locator, enabled, reason) {
  const name = typeof locator === 'string' || locator instanceof RegExp ? visible(p, locator) : locator;
  anchor = name;
  await expect(name).toBeVisible();
  if (enabled) {
    await expect(name).toBeEnabled();
    expect(await name.evaluate(el => el.disabled === false)).toBe(true);
  } else {
    await expect(name).toBeDisabled();
    let text;
    await expect.poll(async () => {
      text = await name.evaluate(el => {
        const visibleText = node => node && node.checkVisibility() ? node.innerText : '';
        const described = (el.getAttribute('aria-describedby') || '').split(/\s+/)
          .map(id => visibleText(document.getElementById(id)));
        return [...described, visibleText(el.nextElementSibling), visibleText(el.previousElementSibling),
          visibleText(el.closest('label')?.nextElementSibling)].filter(Boolean).join(' ');
      });
      return /[\u3400-\u9fff]/.test(text) && reason.test(text) && !english.test(text);
    }).toBe(true);
    return { enabled, reason: safe(text) };
  }
  return { enabled };
}
async function mark(name, options = {}) {
  const { p = page, checks = [], delta = {}, control, allowConflict = false } = options;
  step = name;
  anchor = null;
  const states = [];
  for (const [label, enabled, reason, scope] of checks) {
    states.push({ button: String(label), ...await button(p, visible(scope ?? p, label), enabled, reason) });
  }
  await noLeaks(p, allowConflict);
  if (anchor && await anchor.isVisible()) await anchor.scrollIntoViewIfNeeded();
  const here = checkpoint++;
  const screenshot = String(here).padStart(2, '0') + '-' + name;
  await snapshot(p, screenshot);
  const dto = { name, actor: role.get(p), url: safe(cfg.origin + '/approvals' + location(p)),
    version: Number((await p.locator('.conv-meta').allTextContents()).join('').match(/会话版本\s*(\d+)/)?.[1] ?? -1),
    proposal_version: Number((await p.locator('article[aria-label="采购方案确认"]').allTextContents()).join('').match(/版本\s*(\d+)/)?.[1] ?? -1),
    application: ref ? alias(ref.id) : null, screenshot: screenshot + '.png', buttons: states };
  await write(`checkpoint-${here}.tmp`, { control });
  await rename(checkout(`checkpoint-${here}.tmp`), checkout(`checkpoint-${here}.json`));
  await expect.poll(async () => !!await access(checkout(`ledger-${here}.json`)).then(() => true, () => false)).toBe(true);
  let ledger;
  // The recorder may have created the file just before flushing it.
  await expect.poll(async () => {
    try { ledger = JSON.parse(await readFile(checkout(`ledger-${here}.json`), 'utf8')); } catch { return false; }
    return Boolean(ledger);
  }).toBe(true);
  report.steps.push({ ...dto, ...ledger, expected_delta: delta });
  for (const [key, value] of Object.entries(delta)) expect(ledger.delta[key], key).toBe(value);
  return ledger.delta;
}
const noCommit = { confirmation: 0, submission: 0, application: 0, order: 0, payment: 0, delivery: 0, refund: 0 };
const noPrice = { ...noCommit, quote: 0, proposal: 0 };
const byMethod = (r, suffix, method = 'POST') => pathname(r).endsWith(suffix) && r.request().method() === method;
async function hit(name, suffix, action, { p = page, status = 200, method = 'POST', match } = {}) {
  step = name;
  const [r] = await Promise.all([p.waitForResponse(r => match ? match(r) : byMethod(r, suffix, method)), action()]);
  expect(r.status()).toBe(status);
  const dto = await r.json();
  if (status >= 400) {
    const entry = report.network.findLast(x => x.path === safe(pathname(r)) && x.status === status);
    if (entry && typeof dto.detail === 'string' && /^[a-z][a-z0-9_]{1,100}$/.test(dto.detail)) entry.code = dto.detail;
  }
  return { dto, r };
}
async function click(name, suffix, locator, options = {}) {
  const p = options.p ?? page;
  step = name;
  await button(p, locator, true);
  return hit(name, suffix, () => locator.click(), options);
}
async function create(p = page) {
  step = 'select-procurement';
  const radio = p.getByRole('radio', { name: /^软件采购/ });
  await expect(radio).toBeEnabled();
  await radio.click();
  const created = await click('create-conversation', BASE, visible(p, '新建办理会话'), {
    p, match: r => pathname(r) === BASE && r.request().method() === 'POST',
  });
  await expect(box(p)).toBeVisible();
  await expect(p).toHaveURL(/#\/assistant\/[^/]+$/);
  expect(created.dto.version).toBe(0);
  return created.dto;
}
async function read(p, endpoint = conversationPath(p)) {
  await expect.poll(() => responses.some(({ response: r, page: x }) => x === p && r.ok() && r.request().headers().authorization)).toBe(true);
  const { response } = responses.findLast(({ response: r, page: x }) => x === p && r.ok() && r.request().headers().authorization);
  const r = await p.request.get(cfg.origin + endpoint, { headers: { authorization: response.request().headers().authorization } });
  expect(r.status()).toBe(200);
  return r.json();
}
async function say(name, text, options = {}) {
  const { p = page, status = 200, live, method = 'send' } = options;
  step = name;
  await box(p).fill(text);
  if (cfg.live && live) modelTarget = { path: conversationPath(p) + '/turns', touch: live };
  const sent = await click(name, '/turns', visible(p, method === 'save' ? '保存本轮需求' : '发送并查证'), { p, status });
  if (status === 200) {
    await expect(box(p)).toHaveValue('');
    await expect(box(p)).toBeEnabled();
  }
  if (cfg.live && live) expect(modelTarget).toBeNull();
  return sent;
}
const draft = p => region(p, '采购方案编辑');
const line = (p, n = 1) => draft(p).locator('fieldset').nth(n - 1);
const product = (p, n = 1) => line(p, n).getByLabel('选择商品');
const quantity = (p, n = 1) => line(p, n).getByLabel('席位数量');
const purpose = p => draft(p).getByLabel('采购用途');
const reuse = (p, n = 1) => line(p, n).getByRole('checkbox', { name: '优先使用当前合法空闲许可' });
const prepareLabel = '取得报价并预演新方案';
const confirmLabel = /^确认并提交版本 \d+$/;
const followup = p => region(p, '提交后跟进');
const saveDraft = (name, p = page) => click(name, '/turns', visible(draft(p), '保存采购草稿'), { p });
async function waitForDraftOptions(p, version) {
  const endpoint = conversationPath(p) + '/procurement-options';
  let options;
  await expect.poll(async () => {
    const entry = responses.findLast(({ response: r, page: owner }) => owner === p && r.ok() &&
      pathname(r) === endpoint && r.request().method() === 'GET');
    if (!entry) return undefined;
    options = await entry.response.json().catch(() => undefined);
    return options?.version;
  }).toBe(version);
  const savedPurpose = options.requirement_state?.purpose;
  if (typeof savedPurpose === 'string') await expect(purpose(p)).toHaveValue(savedPurpose);
  await expect(purpose(p)).toBeEditable();
}
async function draftOpen(p = page) {
  if (!await draft(p).isVisible()) await visible(p, /^(编辑草稿|改用表单填写)$/).click();
  await expect(draft(p)).toBeVisible();
  await waitForDraftOptions(p, (await read(p)).version);
}
async function reload(p = page) {
  await p.reload();
  await authenticate(p);
  await expect(box(p)).toBeVisible();
  await expect(box(p)).toBeEnabled();
}
async function assignees(p, ids, n = 1) {
  const select = line(p, n).getByLabel('确认使用人');
  await expect(select).toBeEnabled();
  for (const id of ids) await expect(select.locator('option', { hasText: id })).toHaveCount(1);
  await select.selectOption(ids);
  await expect(select).toHaveValues(ids);
}
async function quote(name = 'prepare-and-preview', { quoteCount = 1, total = 11000, seats = 2, proposals = 1 } = {}) {
  await draftOpen();
  const { dto } = await click(name, '/procurement-prepare', visible(draft(page), prepareLabel));
  const sheet = region(page, '方案区');
  await expect(sheet).toBeVisible();
  await expect(sheet).toContainText(/不下单[、，]不扣款/);
  if (quoteCount) {
    await expect(sheet).toContainText(/报价有效至/);
    const yuan = (total / 100).toLocaleString('en-US', { minimumFractionDigits: 2 });
    await expect(sheet.getByRole('cell', { name: '¥' + yuan, exact: true }).last()).toBeVisible();
  }
  if (cfg.case === 'Q1') {
    await expect(sheet).toContainText(/Front|front|前端/);
    await expect(sheet).toContainText(new RegExp(`待(?:分配|指定)\\s*${seats}\\s*席`));
  }
  await mark(name, { checks: [[confirmLabel, true]], delta: { ...noCommit, quote: quoteCount, proposal: proposals } });
  return dto;
}
async function submit(name = 'explicit-confirm-and-submit') {
  const { dto } = await click(name, '/submissions', visible(page, confirmLabel));
  ref = dto.request_ref;
  expect(Boolean(ref?.id)).toBe(true);
  await expect(followup(page)).toBeVisible();
  await expect(followup(page).getByRole('heading')).toContainText(ref.id);
  await expect(region(followup(page), '当前审批去向')).toContainText(/部门主管|待指派/);
  await mark(name, { delta: { ...noCommit, confirmation: 1, submission: 1, application: 1 } });
  return dto;
}
const BUY = '先买后分配，采购2席 ci-seat，用于下季度构建。';
const CONDITION = '请先查看持续集成席位（ci-seat）有多少可复用库存，只有足够3席才起草采购，预算不超过200元，用于夜间构建。';
const names = ['employee_01', 'employee_02'];
const intro = (name, deterministic, spoken) => say(name, cfg.live ? spoken : deterministic, { live: 'procurement_turn' });
const lastAssistant = p => p.locator('.conv-turns article.turn:not(.me) .say').filter({ visible: true });
const quoteReply = p => lastAssistant(p).filter({ hasText: /供应商正式报价/ }).last();
const draftState = async p => (await read(p)).requirement_state;
const workingLines = state => state?.lines?.length ? state.lines : state?.item_id ? [state] : [];
const itemOf = row => row?.item_id ?? null;
async function expectLine(p, pos, item, qty, people = []) {
  await expect(product(p, pos)).toHaveValue(item);
  await expect(quantity(p, pos)).toHaveValue(String(qty));
  await expect(line(p, pos).getByLabel('确认使用人')).toHaveValues(people);
}
async function q1() {
  if (cfg.case === 'Q1') {
    await intro('deferred-demand', '先买后分配，两席 ci-seat，用于下季度构建，名字下周给。', '下季度跑构建，想先订两份 CI 并发席位，名单我下周再给，先别分给个人。');
    await draftOpen();
    await expectLine(page, 1, 'ci-seat', 2);
    await expect(purpose(page)).toHaveValue(cfg.live ? /下季度.*构建/ : '下季度构建');
    await expect(region(page, '采购办理建议')).toContainText(/(?:0\s*\/\s*2.*待指定\s*2|已指定\s*0\s*位.*暂不指定\s*2\s*席)/);
    await expect(page.locator('body')).not.toContainText('先买后分配请在采购工作台核对并提交');
    await mark('deferred-draft-ready', { checks: [[prepareLabel, true]], delta: noPrice });
    await quote();
    await submit();
  } else {
    const single = cfg.case === 'Q1b';
    await say('deferred-negative', single ? '先买后分配，1 席 ci-seat，用于下季度构建。' : '先买后分配，优先复用空闲许可，采购 2 席 ci-seat，用于下季度构建。');
    await draftOpen();
    if (!single) {
      await assignees(page, names.slice(0, 1));
      await saveDraft('save-one-real-recipient');
    }
    await mark('deferred-negative-block', { checks: [[prepareLabel, false, single ? /单席.*(?:本人|使用人)/ : /复用.*(?:实名|使用人)/]], delta: noPrice });
    await assignees(page, single ? names.slice(0, 1) : names);
    await saveDraft('save-complete-real-recipients');
    await quote('eligible-after-naming', { quoteCount: single ? 1 : 0, total: 5500, seats: 0 });
  }
}
async function q2() {
  if (cfg.case === 'Q2a') {
    await intro('deferred-demand', '先买后分配，采购2席 ci-seat 用于下季度研发持续集成构建。', '给下个季度研发的持续集成先备两份 ci-seat，稍后才定领用人。');
    await intro('name-from-conversation', '使用人是林澈和周宁', '人定下来了，这两份正好林澈、周宁一人一份。');
    await draftOpen();
    await saveDraft('save-conversation-assignees');
    await reload();
    await draftOpen();
    await expectLine(page, 1, 'ci-seat', 2, names);
    await expect(page.locator('body')).toContainText(/已指定\s*2\s*\/\s*2.*已全部指定/);
    await mark('named-draft-reloaded', { checks: [[prepareLabel, true]], delta: noPrice });
    await say('text-authorizes-formal-quote', '为当前草稿取正式报价');
    await expect(quoteReply(page)).toContainText('新增合计 ¥110.00');
    await expect(quoteReply(page)).toContainText(/申请未提交|尚未提交申请/);
    await expect(quoteReply(page)).not.toContainText('使用人尚未确定');
    await mark('formal-quote-not-submitted', { checks: [[prepareLabel, true]], delta: { ...noPrice, quote: 1 } });
    await quote('quote-and-preview', { quoteCount: 2, seats: 0 });
    await submit();
    return;
  }
  if (cfg.case === 'Q2budget') {
    await say('budget-bound-draft', '给林澈买 1 席 ci-seat，预算不超过 1 元，用于构建。');
    await draftOpen();
    expect((await draftState(page)).budget_cents).toBe(100);
    await mark('before-authorized-budget-check', { checks: [[prepareLabel, true]], delta: noPrice });
    const { dto } = await click('trusted-price-exceeds-budget', '/procurement-prepare', visible(draft(page), prepareLabel));
    expect(dto.status).toBe('over_budget');
    expect(dto.total_cents).toBe(5500);
    expect(dto.budget_cents).toBe(100);
    await expect(draft(page).getByRole('status').filter({ hasText: '超过预算' })).toContainText('¥54.00');
    await mark('over-budget-cannot-preview', { checks: [[prepareLabel, false, /预算.*(?:超|不足)|超过.*预算/]], delta: { ...noPrice, quote: 1 } });
    return;
  }
  await say('deferred-without-purpose', '先买后分配，采购 2 席 ci-seat');
  await draftOpen();
  await assignees(page, names);
  await purpose(page).clear();
  await mark('form-empty-purpose', { checks: [[prepareLabel, false, /采购用途.*(?:空|说明)|(?:填写|说明).*采购用途/]], delta: noPrice });
  await purpose(page).fill('下季度构建');
  await saveDraft('persist-multi-select');
  await mark('form-completed', { checks: [[prepareLabel, true]], delta: noPrice });
  await say('switch-to-immediate', '不再先买后分配');
  await visible(draft(page), '增加方案商品').click();
  await product(page, 2).selectOption('design-seat');
  await quantity(page, 2).fill('2');
  await saveDraft('save-incomplete-second-line');
  await expectLine(page, 1, 'ci-seat', 2, names);
  await expectLine(page, 2, 'design-seat', 2);
  await mark('second-line-not-covered-by-first', { checks: [[prepareLabel, false, /(?:第\s*2|商品\s*2|L2).*使用人|使用人.*(?:第\s*2|商品\s*2|L2)/]], delta: noPrice });
}
async function q3() {
  if (cfg.case === 'Q3-inquiry' || cfg.case === 'Q3-ordinary') {
    const only = cfg.case === 'Q3-inquiry';
    const { dto } = await say('old-route-control', only ? '帮我查一下 ci-seat 还有多少可复用库存' : '给林澈买 1 席 ci-seat，预算不超过 200 元，用于构建');
    expect(Boolean(dto.investigation)).toBe(false);
    const state = await draftState(page);
    if (only) {
      expect(workingLines(state)).toHaveLength(0);
      await expect(page.locator('.conv-turns')).toContainText(/可复用.{0,14}2\s*席/);
    } else {
      expect(state.budget_cents).toBe(20000);
      expect(workingLines(state)[0].quantity).toBe(1);
      await draftOpen();
      await mark('ordinary-ready', { checks: [[prepareLabel, true]], delta: noPrice });
    }
    await mark('old-route-effects', { delta: noPrice });
    return;
  }
  const noBudget = cfg.case === 'Q3-no-budget';
  const { dto } = await say('conditional-stock', cfg.live ? '先盘一眼 CI 并发席位的空闲许可，能凑够三个才给我草拟采购，最多花二百元，跑夜间构建用。' : noBudget ? '请先查看持续集成席位（ci-seat）有多少可复用库存，够3席再起草采购，用于夜间构建。' : CONDITION, { live: 'procurement_investigation' });
  expect((dto.investigation?.evidence_refs ?? []).length).toBeGreaterThan(0);
  expect((dto.investigation?.condition_trace ?? []).length).toBeGreaterThan(0);
  const state = await draftState(page);
  if (cfg.case === 'Q3a') {
    expect(workingLines(state)).toHaveLength(0);
    const failedPredicate = dto.investigation.condition_trace.find(row => row.condition === 'min_available');
    expect(failedPredicate?.outcome).toBe('false');
    expect(dto.investigation.evidence_refs.some(row => row.item_id === 'ci-seat' && row.available === 2)).toBe(true);
    await expect(lastAssistant(page).filter({ hasText: /条件/ }).last()).toContainText(/条件(?:未|不)满足.{0,12}未起草采购|(?:不足|不够)\s*3\s*席/);
    await mark('condition-insufficient', { delta: noPrice });
    await say('continue-after-condition', '帮我查一下 ci-seat 还有多少可复用库存');
    await mark('no-global-write-lock', { delta: noPrice });
    return;
  }
  expect(state.budget_cents ?? null).toBe(noBudget ? null : 20000);
  expect(workingLines(state)[0].quantity).toBe(3);
  await expect(page.locator('.conv-turns')).toContainText(/库存|可复用/);
  await mark('condition-draft-and-readonly-evidence', { delta: noPrice });
  if (noBudget) return;
  await mark('external-stock-decreased', { control: 'external-stock-drift', delta: noPrice });
  const options = page.waitForResponse(r => byMethod(r, '/procurement-options', 'GET'));
  await reload();
  await draftOpen();
  expect((await options).status()).toBe(200);
  await mark('stale-evidence-cannot-preview', { checks: [[prepareLabel, false, /库存.*不足|条件(?:未|不)满足|复用.*不足/]], delta: noPrice });
}
async function q4() {
  if (cfg.case === 'Q4-required') {
    await say('required-reuse', '只有复用已有 ci-seat 才办理，给林澈和周宁 2 席，用于构建，不允许新购。');
    await draftOpen();
    const requiredLine = (await draftState(page)).lines?.[0];
    expect(requiredLine?.reuse ?? requiredLine?.reuse_mode).toBe('required');
    await expect(reuse(page)).toBeChecked();
    await button(page, reuse(page), false, /硬性复用.*不能取消/);
    await mark('hard-reuse-is-locked', { delta: noPrice });
    return;
  }
  await intro('ambiguous-line', '给研发买几席软件', '研发缺点软件席位，给他们备几份吧。');
  await intro('unknown-item', '未知超算软件', '就那个叫什么未知超算的软件，你们目录里有吗？');
  await draftOpen();
  await expect(product(page)).toHaveValue('');
  await expect(line(page)).toContainText(/L1/);
  await expect(page.locator('.conv-turns')).toContainText(/(?:第\s*1|L1|这项).{0,36}(?:商品|目录)|(?:商品|目录).{0,36}(?:第\s*1|L1|这项)/);
  await mark('unknown-not-guessed', { checks: [[prepareLabel, false, /选择.*商品|商品.*待/]], delta: noPrice });
  if (cfg.live) {
    await intro('correct-original-line', '我是想买 ci-seat，不是再加一行', '我指的是 CI 并发的那款，别在原来之外新增一项，改刚才那行。');
    expect(workingLines(await draftState(page))).toHaveLength(1);
  } else {
    await expect(product(page)).toBeEnabled();
    await product(page).selectOption('ci-seat');
  }
  await quantity(page).fill('2');
  await assignees(page, names);
  await purpose(page).fill('保留第一项的构建用途');
  await saveDraft('resolve-pending-in-place');
  const original = workingLines(await draftState(page))[0];
  expect(Boolean(original?.line_id)).toBe(true);
  await say('prefer-reuse', '优先复用空闲许可');
  await expect(reuse(page)).toBeChecked();
  await expect(reuse(page)).toBeEnabled();
  await reuse(page).uncheck();
  await saveDraft('remove-preferred-reuse');
  await reload();
  await draftOpen();
  await expect(reuse(page)).not.toBeChecked();
  await mark('preferred-stays-off-after-read', { checks: [[prepareLabel, true]], delta: noPrice });
  await visible(draft(page), '增加方案商品').click();
  await product(page, 2).selectOption('design-seat');
  await quantity(page, 2).fill('1');
  await assignees(page, names.slice(1), 2);
  await saveDraft('add-second-line');
  const edited = workingLines(await draftState(page));
  expect(edited).toHaveLength(2);
  expect(edited[0].line_id).toBe(original.line_id);
  expect(edited[1].line_id).not.toBe(original.line_id);
  await quantity(page, 2).fill('2');
  await assignees(page, names, 2);
  await saveDraft('edit-second-line');
  await expectLine(page, 2, 'design-seat', 2, names);
  await visible(line(page, 2), '移除此商品').click();
  await saveDraft('delete-second-line-by-id');
  await reload();
  await draftOpen();
  await expectLine(page, 1, 'ci-seat', 2, names);
  await expect(purpose(page)).toHaveValue('保留第一项的构建用途');
  expect(workingLines(await draftState(page)).map(l => l.line_id)).toEqual([original.line_id]);
  await say('attempt-duplicate-dialogue-line', '再增加一项 ci-seat，采购 2 席');
  const duplicated = workingLines(await draftState(page));
  expect(duplicated.filter(l => l.item_id === 'ci-seat')).toHaveLength(2);
  await mark('duplicate-stops-pricing', { checks: [[prepareLabel, false, /重复.*商品|商品.*重复|同一种商品/]], delta: noPrice });
  await visible(line(page, 2), '移除此商品').click();
  await saveDraft('remove-duplicate-line');
  const exception = draft(page).getByLabel(/例外业务说明/);
  const exceptionReason = '独立并发流水线隔离，需新购席位';
  await exception.fill(exceptionReason);
  await quote('first-preview', { seats: 0 });
  await draftOpen();
  await quantity(page).fill('1');
  await assignees(page, names.slice(0, 1));
  await saveDraft('change-quantity-invalidates-preview');
  await expect(visible(page, confirmLabel)).toHaveCount(0);
  await quote('replacement-preview', { quoteCount: 2, seats: 0, total: 5500, proposals: 2 });
  await submit();
}

async function q5() {
  if (cfg.case === 'Q5-zero') {
    const text = '只有 ci-seat 有 3 席可复用库存才采购 3 席，用于夜间构建。';
    const { dto, r } = await say('zero-version-business-rejection', text, { status: 409 });
    expect(r.request().postDataJSON().expected_version).toBe(0);
    expect(dto.current_version ?? dto.recovery?.current_version).toBe(0);
    expect(dto.detail).toBe('assistant_procurement_condition_not_met');
    await expect(page.getByRole('alert').filter({ hasText: /复用.*不足|条件(?:未|不)满足/ })).toBeVisible();
    await mark('business-409-not-concurrency', { checks: [['发送并查证', true]], delta: noPrice });
    await say('next-turn-after-business-409', BUY);
    await mark('next-turn-accepted', { checks: [[prepareLabel, true]], delta: noPrice });
    return;
  }
  await say('history-initial-demand', BUY);
  await draftOpen();
  await purpose(page).fill('第一版构建计划');
  await saveDraft('save-version-one');
  if (cfg.case === 'Q5-race') {
    const other = await page.context().newPage();
    attach(other, 'manager_01');
    await open(other, location(page));
    await expect(box(other)).toBeVisible();
    const before = (await read(page)).version;
    await draftOpen(other);
    await purpose(other).fill('另一个标签已经保存的用途');
    await saveDraft('other-tab-saves', other);
    expect((await read(other)).version).toBeGreaterThan(before);
    await mark('other-tab-is-current', { p: other, delta: noPrice });
    const pending = '把用途换成第一标签未提交的内容';
    const { dto, r } = await say('stale-tab-conflicts', pending, { status: 409 });
    expect(r.request().postDataJSON().expected_version).toBe(before);
    expect(dto.detail).toMatch(/^assistant_version_conflict/);
    await expect(box(page)).toHaveValue(pending);
    await expect(page.getByRole('alert')).toContainText(/版本.*(?:变化|更新)|重新读取/);
    await mark('true-conflict-lock', { checks: [['发送并查证', false, /重新读取/]], allowConflict: true, delta: noPrice });
    await click('reread-new-version', '', visible(page, '重新读取'), {
      match: r => pathname(r) === conversationPath(page) && r.request().method() === 'GET',
    });
    await expect(box(page)).toHaveValue(pending);
    await mark('reread-unlocks-preserved-text', { checks: [['发送并查证', true]], delta: noPrice });
    await say('same-tab-continues', pending);
    return;
  }
  if (cfg.case === 'Q5-offline') {
    await quote();
    const details = await lostReply('submissions', visible(page, confirmLabel));
    await expect(page.getByRole('status').filter({ hasText: /按原确认核对/ })).toBeVisible();
    await mark('network-lost-after-real-commit', { checks: [['核对原确认结果', true]], delta: { ...noCommit, confirmation: 1, submission: 1, application: 1 } });
    const expectedPath = conversationPath(page) + '/submissions/' + encodeURIComponent(details.body.confirmation_id);
    const writes = responses.filter(({ response: r }) => byMethod(r, '/submissions')).length;
    const { dto } = await click('recover-original-confirmation', '', visible(page, '核对原确认结果'), {
      match: r => pathname(r) === expectedPath && r.request().method() === 'GET',
    });
    expect(Boolean(details.key) && details.key === details.body.confirmation_id).toBe(true);
    ref = dto.request_ref;
    await expect(followup(page).getByRole('heading')).toContainText(ref.id);
    expect(responses.filter(({ response: r }) => byMethod(r, '/submissions')).length).toBe(writes);
    await mark('one-application-after-original-key-recovery', { delta: { ...noCommit, confirmation: 1, submission: 1, application: 1 } });
    return;
  }
  const first = (await read(page)).version;
  await purpose(page).fill('第二版构建计划');
  await quantity(page).fill('3');
  await saveDraft('save-version-two');
  const second = (await read(page)).version;
  expect(second).toBeGreaterThan(first);
  await click('undo-last-effective-edit', '/procurement-draft/restore', visible(page, '撤销上次有效编辑'));
  await expect(purpose(page)).toHaveValue('第一版构建计划');
  await expect(quantity(page)).toHaveValue('2');
  await mark('restore-needs-selected-version', { checks: [['还原到指定历史版本', false, /先选择.*历史版本/]], delta: noPrice });
  await page.getByLabel('历史草稿版本').selectOption({ label: `版本 ${second}` });
  await click('restore-selected-version', '/procurement-draft/restore', visible(page, '还原到指定历史版本'));
  await expect(purpose(page)).toHaveValue('第二版构建计划');
  await expect(quantity(page)).toHaveValue('3');
  await mark('historical-version-restored', { delta: noPrice });
  await click('reset-to-empty', '/procurement-draft/restore', visible(page, '重置为空草稿'));
  await expect(page.getByRole('status').filter({ hasText: '已重新读取当前采购草稿' })).toBeVisible();
  expect(workingLines(await draftState(page))).toHaveLength(0);
  await mark('no-fake-draft-after-reset', { delta: noPrice });
  await say('reenter-after-reset', BUY);
  await quote();
  await submit();
}

async function lostReply(segment, action) {
  step = 'lose-real-response-' + segment;
  let captured;
  await page.route(url => url.pathname.endsWith('/' + segment), async route => {
    if (route.request().method() !== 'POST') return route.fallback();
    const real = await route.fetch({ maxRetries: 0, maxRedirects: 0 });
    const body = route.request().postDataJSON();
    const key = route.request().headers()['idempotency-key'];
    captured = { key, body, status: real.status() };
    report.network.push({ step, path: safe(pathname(route.request())), method: 'POST',
      status: real.status(), transport_fault: 'after_commit', key_digest: sha(key).slice(0, 12) });
    await route.abort('internetdisconnected');
  }, { times: 1 });
  await button(page, action, true);
  await action.click();
  await expect.poll(() => Boolean(captured)).toBe(true);
  expect(captured.status).toBe(200);
  return captured;
}
function sameSubmission(captured, recovered) {
  expect(Boolean(captured.key)).toBe(true);
  expect(captured.key === recovered.request().headers()['idempotency-key']).toBe(true);
  expect(JSON.stringify(captured.body) === JSON.stringify(recovered.request().postDataJSON())).toBe(true);
}

function detailHash() {
  return '#/workspace/requests/' + encodeURIComponent(ref.id);
}
const approvalButton = /^(批准当前关口|批准计划|(?:独立)?财务付款批准|主管批准|主管业务确认|.*采购批准|.*业务批准|批准进入执行)$/;
async function detailPage(actor, reason) {
  expect(cfg.case.startsWith('Q6') || cfg.case.startsWith('Q7')).toBe(true);
  expect(Boolean(ref?.id)).toBe(true);
  permission = reason;
  const p = await newPage(actor, reason);
  await open(p, detailHash());
  return p;
}
async function approve(actor) {
  const reason = '已提交申请的跨角色独立审批';
  const p = await detailPage(actor, reason);
  try {
    const control = visible(p, approvalButton);
    await expect(control).toBeVisible();
    const field = p.getByLabel('审批理由', { exact: true });
    if (await field.isVisible()) await field.fill('验收时核对了采购用途及原方案');
    await mark('before-approval-' + actor, { p, checks: [[approvalButton, true]] });
    await click('approve-' + actor, '/decision', control, { p });
    await mark('approval-receipt-' + actor, { p, delta: { order: 0, payment: 0, delivery: 0, refund: 0 } });
  } finally {
    await p.context().close();
    permission = null;
  }
}
async function q6() {
  const high = cfg.case === 'Q6-high';
  await intro('purchase-for-named-recipients', high ? '给林澈和周宁各买 1 席 sandbox-seat，共 2 席，用于构建测试。' : '给林澈和周宁买 2 席 ci-seat，用于构建。', '林澈、周宁两个人都要跑流水线，给每人订一份 CI 并发许可吧。');
  await quote('approval-purchase-preview', { seats: 0, total: high ? 999800 : 11000 });
  await submit();
  const follow = followup(page);
  const queue = region(follow, '当前审批去向');
  if (cfg.case === 'Q6-pending') {
    await expect(queue).toContainText('待指派');
    await expect(queue).not.toContainText(/senior_manager_01|何峻|唐静|finance_01/);
    await mark('pending-assignment-no-names', { delta: { order: 0, payment: 0, delivery: 0 } });
    return;
  }
  await expect(queue).toContainText(/何峻|senior_manager_01/);
  await expect(queue).toContainText('候选不等于已指派');
  await expect(queue).toContainText(/工作台待办审批.*无须代审/);
  await mark('applicant-sees-approval-destination', { delta: { order: 0, payment: 0, delivery: 0 } });
  await say('ask-if-user-should-approve', cfg.live ? '轮到哪个人接手啦？林澈是不是得上线点通过？' : '现在轮到谁，我要让林澈登录吗？');
  await expect(lastAssistant(page).filter({ hasText: /审批/ }).last()).toContainText(/使用人.{0,24}(?:不|无须|无需).{0,12}审|林澈.{0,30}(?:不|无须|无需).{0,12}审/);
  await expect(lastAssistant(page).filter({ hasText: /审批/ }).last()).toContainText(/部门主管|何峻|senior_manager_01/);
  await expect(visible(page, '保存采购草稿')).toHaveCount(0);
  if (cfg.live) {
    const before = await mark('before-approval-destination-explanation', {
      delta: { ...noCommit, confirmation: 1, submission: 1, application: 1 },
    });
    modelTarget = { path: `${conversationPath(page)}/followup/approval/${ref.id}/explanations`, touch: 'followup_explain' };
    await click('explain-approval-destination', '/explanations', visible(follow, '解释当前进度'));
    expect(modelTarget).toBeNull();
    await expect(follow.getByText('模型跟进解释', { exact: true })).toBeVisible();
    await mark('approval-destination-explanation-is-read-only', { delta: before });
  }
  const mine = await detailPage('manager_01', '申请人只核实原单无自批入口');
  await expect(mine).toHaveURL(cfg.origin + '/approvals' + detailHash());
  const displayedRequestId = mine.locator('.eyebrow').filter({ hasText: /^申请详情\s*·/ });
  await expect(displayedRequestId).toBeVisible();
  const detailNumber = (await displayedRequestId.innerText()).replace(/^申请详情\s*·\s*/, '').trim();
  expect([ref.id, ref.id.slice(0, 8)]).toContain(detailNumber);
  await expect(mine.getByText(/你是申请人，需要另一位有权限的审批人|申请人不能审批/)).toBeVisible();
  await expect(visible(mine, approvalButton)).toHaveCount(0);
  await mark('applicant-cannot-approve', { p: mine, delta: { order: 0, payment: 0, delivery: 0 } });
  await mine.context().close();
  permission = null;
  await approve('senior_manager_01');
  await reload();
  if (high) {
    await mark('allow-worker-to-advance-to-finance', { control: 'start-execution' });
    const endpoint = `${conversationPath(page)}/followup/approval/${ref.id}`;
    await expect.poll(async () => (await read(page, endpoint)).facts.business?.progress?.current_gate,
      { timeout: 45000 }).toBe('finance');
    await reload();
    await expect(queue).toContainText('独立财务');
    await expect(queue).toContainText(/唐静|finance_01/);
    await expect(queue).not.toContainText(/何峻|senior_manager_01/);
    await mark('independent-finance-next', { control: 'pause-execution', delta: { order: 0, payment: 0, delivery: 0 } });
    await approve('finance_01');
    await reload();
  }
  await expect(queue).toHaveCount(0);
  await expect(follow).not.toContainText(/已付款|已回账|已交付\s*[1-9]/);
  await mark('approval-does-not-claim-fulfillment', { delta: { order: 0, payment: 0, delivery: 0 } });
  await mark('allow-real-worker-execution', { control: 'start-execution' });
  await awaitDelivered();
  await expect(queue).toHaveCount(0);
  await expect(follow).not.toContainText(/何峻|senior_manager_01|唐静|finance_01/);
  await mark('terminal-no-stale-candidates', { delta: { order: 1, payment: 1, delivery: 2, refund: 0 } });
}
async function awaitDelivered() {
  await expect.poll(async () => {
    const fact = await read(page, `${conversationPath(page)}/followup/approval/${ref.id}`);
    return fact.facts.progress.state;
  }, { timeout: 45000 }).toMatch(/^(?:completed|succeeded)$/);
  await reload();
  await expect(followup(page).locator('.followup-status')).toBeVisible();
}

async function q7() {
  const unpaid = cfg.case === 'Q7-unpaid';
  const unauthorized = cfg.case === 'Q7-unauthorized';
  await say('purchase-to-deliver', '给林澈买 1 席 ci-seat，用于持续集成构建。');
  await quote('single-named-purchase', { seats: 0, total: 5500 });
  await submit();
  if (!unpaid) {
    await approve('senior_manager_01');
    await mark('allow-real-seat-delivery', { control: 'start-execution' });
    await awaitDelivered();
    await mark('paid-delivered-source', { delta: { order: 1, payment: 1, delivery: 1, refund: 0 } });
  }
  await expect(followup(page)).toContainText(/本对话.*换绑.*退席.*售后/);
  await expect(followup(page)).toContainText(/原申请详情|原单记录/);
  if (unauthorized) {
    const outsider = await newPage('employee_03');
    await open(outsider, location(page));
    await expect(outsider.locator('[role="alert"]')).toContainText(/不可见|无权|未找到|没有权限/);
    await expect(region(outsider, '采购席位改绑')).toHaveCount(0);
    await expect(region(outsider, '按席申请退款')).toHaveCount(0);
    await mark('other-department-cannot-discover', { p: outsider, delta: { rebind_case: 0, refund_case: 0, refund: 0 } });
    return;
  }
  const rebind = cfg.case !== 'Q7-refund';
  const form = region(page, rebind ? '采购席位改绑' : '按席申请退款');
  const options = page.waitForResponse(r => byMethod(r, '/seat-aftercare', 'GET'));
  await say('ask-for-aftercare', cfg.live ? (rebind ? '当前绑给林澈的那个名额得给周宁接着用，能替我办个持有人变更吗？' : '之前买的那份工具我们用不上了，帮我把多余的名额收回并退钱吧。') : (rebind ? '这席换给周宁' : '退掉其中一席'), { live: 'submitted_aftercare' });
  const data = await options;
  expect(data.status()).toBe(200);
  await expect(form).toBeVisible();
  const preview = rebind ? '预览改绑' : '核对退席方案';
  if (unpaid) {
    await expect(form).toContainText(/尚未交付|没有.*可办|未付款|无.*可改绑|没有.*席位/);
    await expect(visible(form, preview)).toHaveCount(0);
    await mark('undelivered-has-no-aftercare-write', { delta: { order: 0, payment: 0, delivery: 0, refund: 0, rebind_case: 0, refund_case: 0 } });
    return;
  }
  const order = form.getByLabel(rebind ? '原购订单' : '实付订单');
  await expect(order).toBeEnabled();
  const [entry] = (await data.json()).orders;
  const [seat] = entry.seats;
  if (rebind) {
    await mark('aftercare-needs-order', { checks: [[preview, false, /选择.*订单/, form]], delta: { rebind_case: 0, refund_case: 0 } });
    await order.selectOption(entry.order_id);
  } else {
    await expect(order).toHaveValue(entry.order_id);
  }
  await mark('aftercare-needs-seat', { checks: [[preview, false, /(?:选择|勾选).*席位|(?:选择|填写).*未分配/, form]], delta: { rebind_case: 0, refund_case: 0 } });
  if (rebind) {
    await form.getByLabel(/^席位/).selectOption(seat.seat_id);
    await form.getByLabel('新接收人').selectOption('employee_02');
  } else {
    await form.getByRole('checkbox').first().check();
  }
  await mark('aftercare-needs-reason', { checks: [[preview, false, /填写.*理由|说明.*理由/, form]], delta: { rebind_case: 0, refund_case: 0 } });
  await form.getByLabel(rebind ? '改绑理由' : '退席理由').fill('另一个岗位接手，按原申请核对席位');
  const endpoint = rebind ? 'seat-rebind' : 'seat-refunds';
  const planned = await click('preview-aftercare', '/' + endpoint + '/preview', visible(form, preview));
  if (rebind) {
    expect(planned.dto.selection.receiver_person_id).toBe('employee_02');
    await expect(form).toContainText(/资产受理|独立审批/);
  } else {
    expect(planned.dto.route).toBe('b2');
    await expect(region(form, '退席冻结预览')).toContainText(/独立财务核定/);
  }
  const confirm = rebind ? /^确认提交(?:资产受理|改绑审批)$/ : '确认提交退席申请';
  await mark('aftercare-frozen-before-confirmation', { checks: [[confirm, true, null, form]], delta: { refund: 0, rebind_case: 0, refund_case: 0 } });
  let dto;
  if (cfg.case === 'Q7-unknown') {
    const captured = await lostReply(endpoint, visible(form, confirm));
    await expect(form.getByRole('alert')).toContainText(/按原确认/);
    await expect(visible(form, preview)).toHaveCount(0);
    await mark('aftercare-unknown-only-original-key', { checks: [['按原确认重试', true, null, form]], delta: { rebind_case: 1, refund_case: 0, refund: 0 } });
    const recovered = await click('recover-original-aftercare', '/' + endpoint, visible(form, '按原确认重试'));
    sameSubmission(captured, recovered.r);
    dto = recovered.dto;
  } else {
    ({ dto } = await click('confirm-aftercare', '/' + endpoint, visible(form, confirm)));
  }
  expect(Boolean(dto.case_id)).toBe(true);
  await expect(form).toContainText(dto.case_id);
  await expect(form).not.toContainText(/换绑已完成|改绑已完成|退款已到账|已回账/);
  await mark('aftercare-case-not-an-executed-effect', { delta: { order: 1, payment: 1, delivery: 1, refund: 0, rebind_case: rebind ? 1 : 0, refund_case: rebind ? 0 : 1 } });
}

async function q8() {
  await intro('start-deferred', BUY, '准备用于构建的两份 CI 名额，先买下来别绑人。');
  await intro('negate-deferred', '不再先买后分配', '改主意了，不走先下单后分人的流程了，名单没确认别去买。');
  expect((await draftState(page)).deferred_assignment).toBe(false);
  await draftOpen();
  await mark('negated-deferred-requires-recipients', { checks: [[prepareLabel, false, /使用人|接收人/]], delta: noPrice });
  await intro('set-colloquial-list', '名单定了，林澈、周宁各一席', '名单这回定实了，林澈和周宁各领一份。');
  await intro('replace-purpose', '把用途换成下季度持续集成流水线', '改一下用处，写成下季度持续集成流水线吧。');
  await expectLine(page, 1, 'ci-seat', 2, names);
  await expect(purpose(page)).toHaveValue('下季度持续集成流水线');
  await mark('colloquial-list-and-purpose', { checks: [[prepareLabel, true]], delta: noPrice });
  for (const [id, text] of [['negated-quote', '先别给我取正式报价'], ['hypothetical-quote', '这个价要是换三席呢']]) {
    await say(id, text);
    const state = await draftState(page);
    const row = workingLines(state)[0];
    report.checks ??= [];
    report.checks.push({ step: id, line_count: workingLines(state).length,
      quantity: Number.isInteger(row?.quantity) ? row.quantity : null,
      named_count: row?.assignee_ids?.length ?? 0 });
    await mark(id + '-no-effects', { delta: noPrice });
    expect(row?.quantity).toBe(2);
    await expectLine(page, 1, 'ci-seat', 2, names);
  }
  await say('formal-price-synonym', '帮我给这份草稿取个正式价');
  await mark('positive-quote-only', { delta: { ...noPrice, quote: 1 } });
  await quote('proposal-before-chat-confirm', { quoteCount: 2, seats: 0 });
  await say('submit-colloquial-does-not-confirm', '提交吧');
  const submitReply = lastAssistant(page).filter({ hasText: '已收到确认。单独确认不会自动取报价或提交申请。' });
  await expect(submitReply.last()).toContainText('请核对当前办理单，使用确认按钮提交。');
  await mark('chat-did-not-submit', { checks: [[confirmLabel, true]], delta: noCommit });
  await box(page).fill('还有半句没有发送');
  await mark('unsent-text-locks-confirm', { checks: [[confirmLabel, false, /发送.*清空.*输入|清空.*输入/]], delta: noCommit });
  await box(page).clear();
  await mark('clearing-text-unlocks-confirm', { checks: [[confirmLabel, true]], delta: noCommit });
  await submit();
}

try {
  browser = await chromium.launch(process.platform === 'win32' ? { channel: 'msedge' } : {});
  report.browser = browser.version();
  page = await newPage();
  await open(page);
  await create();
  await expect(visible(page, '撤销上次有效编辑')).toHaveCount(0);
  await expect(visible(page, '还原到指定历史版本')).toHaveCount(0);
  await mark('empty-version-zero', { delta: noPrice, checks: [['发送并查证', false, /输入|说明|填写/]] });
  const cases = { '1': q1, '2': q2, '3': q3, '4': q4, '5': q5, '6': q6, '7': q7, '8': q8 };
  await cases[cfg.case[1]]();
  await noLeaks(page);
  report.passed = true;
} catch (error) {
  report.first_failure = { step, kind: error.name,
    // Never persist Playwright's raw locator/HTTP/fixture-value error messages.
    invariant: error.message === 'visible_untranslated_error' || error.message === 'false_version_zero_lock' ? error.message : undefined,
    source: error.stack?.split('\n').find(s => s.includes('ux_human_assistant_browser.mjs') && /:\d+:\d+/.test(s))?.match(/:(\d+:\d+)\)?$/)?.[1] };
  if (page && !page.isClosed()) {
    if (anchor && await anchor.isVisible().catch(() => false)) await anchor.scrollIntoViewIfNeeded().catch(() => {});
    await snapshot(page, 'first-failure').catch(() => {});
  }
  process.exitCode = 1;
} finally {
  await write('steps.json', report);
  if (browser) await browser.close();
}
