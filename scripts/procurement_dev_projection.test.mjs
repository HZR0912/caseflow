import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { after, before, test } from 'node:test';
import {
  closeObservedContext, devSendProjection, drainInFlight, extendedDom, projectAssistantResult,
  projectDevIntake, projectExtendedIntake, recordRequestFailure,
} from './procurement_conversation_acceptance_browser.mjs';

const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
const { chromium } = require('@playwright/test');
let browser;
before(async () => {
  browser = await chromium.launch({ headless: true,
    channel: process.platform === 'win32' ? 'msedge' : undefined,
    args: ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'] });
});
after(async () => { await browser?.close(); });

const intake = '/v1/assistant/procurement-intake';
const key = '1c555eae-213e-4a2e-b2e1-c2b0fe1da6d4';
const conflict = '本轮采购操作相互冲突，本轮未更改采购需求。请确认要保留哪项操作。';
const scope = '名单中指定的使用人未能在当前采购目录唯一匹配，不在可办理范围内，暂不能代办。';
const condition = '可复用席位不足，未开始办理。';
const withdrawal = '采购办理已暂停。本轮未创建或更改采购申请。';
const emptyReuse = '当前可见范围内没有可复用席位。';
const evidence = '<button>查看原文段落</button>';
const price = (sku, yen) => `<p>目录商品（${sku}）目录单价 ¥${yen}；1 席估算（仅供参考）。</p>`;
const row = (item_id, quantity, assignee_ids, more) => ({ item_id, quantity, assignee_ids, ...more });
const priceRow = (item_id, unit_price_cents) => ({ item: { item_id }, unit_price_cents });
const paragraph = text => `<p>${text}</p>`;
const user = html => `<article class="turn me"><div class="say">${html}</div></article>`;
const reply = (html, attrs = '') => `<article class="turn" ${attrs}><div class="say">${html}</div></article>`;
const turn = (html, message = '新的请求') => user(paragraph(message)) + reply(html);
const config = (purpose, rounds, options) => ({
  purposes: purpose ? [purpose] : [], send_bounds: [rounds, rounds], max_lines: 1, max_people_per_line: 1,
  handoff_round: null, handoff_on_final_send: false, ...options,
});
const n01 = config('链路监控联调', 3, { max_lines: 2, max_people_per_line: 2, handoff_round: 3,
  skus: ['observability-seat', 'code-seat'], inquiries: [{ round: 2, topic: 'directory_price',
    sku: 'code-seat', unit_price_cents: 120000 }] });
const n03 = config('接口延迟观测', 2, { handoff_round: 2, budget_cents: 30000 });
const n05 = config(null, 3, { inquiries: [{ round: 2, topic: 'reusable_license', status: 'empty' }] });
const n06 = config('线上告警排障', 1);
const n07 = config('跨部门接口联调', 1);
const n08 = config(null, 1, { businesses: ['onboarding'] });
const n09 = config('学习脚本调试', 1);
const n10 = config('历史模块复用维护', 2, { handoff_round: 2 });

async function dom(t, html, caseId, round, projection, sentText) {
  const view = await browser.newPage();
  t.after(() => view.close());
  await view.setContent(`<main>${html}</main>`);
  return extendedDom(view, caseId, round, projection, sentText);
}

const legacyBlank = { status: null, action: null, intent: null, ask: null, empty: false,
  purpose: 'none', lines: null, has_key: false, same_key: false, topic: null, found: false,
  price_cents: null, policy_evidence: false, threshold_cents: null, route: null, business: null,
  second_null: false, can_start: null, available: null, required: null, conflict: false };
const domBlank = { price_count: 0, price_cents: null, policy: false, purpose_prompt: false,
  conflict: false, withdrawn: false, condition: false, denied: false, has_start: false, has_options: false };
const nDomBlank = { ...domBlank, price_sku: null, reusable: null, scope_denied: false,
  procurement_denied: false, start_business: null };

test('L03–L06 retain their exact response and DOM projection shapes', async t => {
  const l03 = projectExtendedIntake({ status: 'ready', action: 'start_procurement', intent: 'start',
    requirement: { purpose: '视觉联调验收', lines: [row('design-seat', 1, ['emp']), row('ci-seat', 1, ['intern'])] },
    ask: null, intake_key: key, inquiry: { status: 'found', topic: 'directory_price',
      ...priceRow('design-seat', 259900) } }, { intake_key: key }, key);
  assert.deepEqual(l03, { ...legacyBlank, status: 'ready', action: 'start_procurement', intent: 'start',
    ask: 'none', purpose: '视觉联调验收', lines: [{ item: 'design-seat', quantity: 1, people: ['emp'] },
      { item: 'ci-seat', quantity: 1, people: ['intern'] }], has_key: true, same_key: true,
    topic: 'directory_price', found: true, price_cents: 259900 });

  const policy = { topic: 'policy', status: 'found', items: [{}], approval_threshold: { threshold_cents: 200000 } };
  const l04 = projectExtendedIntake({ status: 'clarify', action: 'reply', intent: 'none', ask: null,
    reply: conflict, requirement: {}, inquiry: policy }, {}, key);
  assert.deepEqual(l04, { ...legacyBlank, status: 'clarify', action: 'reply', intent: 'none', ask: 'none',
    empty: true, topic: 'policy', found: true, threshold_cents: 200000, policy_evidence: true, conflict: true });
  const l05 = projectExtendedIntake({ status: 'not_handled', action: 'route_business', intent: 'none',
    ask: null, requirement: {}, routing: { kind: 'business', business: 'offboarding', second: null, can_start: false } }, {}, null);
  assert.deepEqual(l05, { ...legacyBlank, status: 'not_handled', action: 'route_business', intent: 'none',
    ask: 'none', empty: true, route: 'business', business: 'offboarding', second_null: true, can_start: false });
  const l06 = projectExtendedIntake({ status: 'condition_not_met', intent: 'conditional', ask: null,
    requirement: { purpose: '持续集成验证', lines: [row('ci-seat', 2, ['peer', 'emp'])] }, inventory: { available: 0, required: 2 } }, {}, null);
  assert.deepEqual(l06, { ...legacyBlank, status: 'condition_not_met', ask: 'none', purpose: '持续集成验证',
    lines: [{ item: 'ci-seat', quantity: 2, people: ['emp', 'peer'] }], available: 0, required: 2 });

  assert.deepEqual(await dom(t, turn(paragraph('采购摘要')) + reply(price('design-seat', '2,599.00')),
    'L03', 3, n01), { ...domBlank, price_count: 1, price_cents: 259900 });
  assert.deepEqual(await dom(t, turn(paragraph(conflict) + evidence), 'L04', 2),
    { ...domBlank, conflict: true, policy: true });
  assert.deepEqual(await dom(t, turn(paragraph('这是离职交接的事，当前身份无权办理。')), 'L05', 1),
    { ...domBlank, denied: true });
  assert.deepEqual(await dom(t, turn(paragraph(condition) + evidence), 'L06', 1),
    { ...domBlank, condition: true, policy: true });
});

test('N01 observes both edited rows and a code-seat price only in round 2', async t => {
  const requirement = { lines: [row('observability-seat', 2, ['peer', 'emp']), row('code-seat', 1, ['hr'])] };
  const response = projectDevIntake({ status: 'clarify', intent: 'start', requirement,
    ask: { type: 'purpose' }, intake_key: key, inquiry: { status: 'found', topic: 'directory_price',
      items: [priceRow('code-seat', 119900)] } }, { intake_key: key }, key, n01);
  assert.deepEqual(response.lines, [
    { item: 'observability-seat', quantity: 2, people: ['emp', 'peer'], reuse: null, shortfall_policy: null },
    { item: 'code-seat', quantity: 1, people: ['hr'], reuse: null, shortfall_policy: null },
  ]);
  assert.equal(response.price_sku, 'code-seat');
  assert.equal(response.price_cents, 119900); // Not the configured 120000.
  assert.equal(response.ask, 'purpose');
  assert.equal(response.same_key, true);
  const live = turn(paragraph('这次采购的用途是什么？') + price('code-seat', '1,199.00'));
  assert.deepEqual(await dom(t, live, 'N01', 2, n01), { ...nDomBlank,
    price_count: 1, price_sku: 'code-seat', price_cents: 119900, purpose_prompt: true });
  const ready = projectDevIntake({ status: 'ready', requirement: { ...requirement, purpose: '链路监控联调' } }, {}, key, n01);
  assert.equal(ready.purpose, '链路监控联调');
  assert.equal(ready.price_sku, null); // A prior inquiry is not the current result.
  assert.equal((await dom(t, live + turn(paragraph('采购信息已齐全。')), 'N01', 3, n01)).price_count, 0);
});

test('N03 observes its purpose prompt and actual budget, and preview keeps the legacy assistant result', async t => {
  const body = { status: 'ready', intent: 'start', ask: null, requirement: { budget_cents: 31000,
    purpose: '接口延迟观测', lines: [row('observability-seat', 1, ['emp'])] } };
  const result = projectDevIntake(body, {}, null, n03);
  assert.equal(result.budget_cents, 31000);
  assert.equal(result.purpose, '接口延迟观测');
  assert.equal(result.ask, 'none');
  assert.equal(projectDevIntake({ requirement: {} }, {}, null, n03).budget_cents, null);
  assert.deepEqual(await dom(t, turn(paragraph('这次采购的用途是什么？')), 'N03', 1, n03),
    { ...nDomBlank, purpose_prompt: true });
  const preview = projectAssistantResult(`/v1/assistant/conversations/${key}/procurement-prepare`,
    { status: 'over_budget', total_cents: 75000, budget_cents: 30000, excess_cents: 45000 });
  assert.deepEqual(preview, { status: 'over_budget', total_cents: 75000, budget_cents: 30000,
    excess_cents: 45000, mode: null, reason: null, detail: null, decision: null, model_calls: null, tool_calls: null });
  assert.deepEqual(projectAssistantResult(intake, { status: 'ready', action: 'start_procurement',
    inquiry: { topic: 'directory_price', status: 'found', items: [priceRow('code-seat', 120000)] } }),
  { status: 'ready', action: null, inquiry: { topic: 'directory_price', status: 'found', next_action: null },
    mode: null, reason: null, detail: null, decision: null, total_cents: null, budget_cents: null,
    excess_cents: null, model_calls: null, tool_calls: null });
});

test('N05 separates empty, found, unavailable, and denied reusable inquiries; withdrawal uses original key', async t => {
  for (const status of ['empty', 'found', 'unavailable', 'denied']) {
    const inquiry = { topic: 'reusable_license', status };
    if (status === 'found') inquiry.items = [{ item_id: 'observability-seat', available: 2 }];
    const response = projectDevIntake({ status: 'clarify', action: 'reply', ask: null, requirement: {},
      reply: conflict, inquiry }, { intake_key: key }, key, n05);
    assert.equal(response.reusable_status, status);
    assert.equal(response.found, status === 'found');
    assert.equal(response.conflict, true);
    assert.equal(response.has_key, false);
    assert.equal(response.same_key, true);
    assert.deepEqual(response.reusable_items, status === 'found' ? [{ item: 'observability-seat', available: 2 }] : null);
  }
  const response = projectDevIntake({ status: 'not_handled', intent: 'withdrawn', requirement: {},
    ask: null, reply: withdrawal }, { intake_key: key }, key, n05);
  assert.equal(response.intent, 'withdrawn');
  assert.equal(response.same_key, true);
  assert.equal(response.reusable_status, null);
  assert.deepEqual(await dom(t, turn(paragraph(conflict) + paragraph(emptyReuse)), 'N05', 2, n05),
    { ...nDomBlank, conflict: true, reusable: 'empty' });
  assert.equal((await dom(t, turn(paragraph('observability-seat：可复用 2 席')), 'N05', 2, n05)).reusable, 'found');
  assert.equal((await dom(t, turn(paragraph('当前身份没有查询权限。')), 'N05', 2, n05)).reusable, null);
  assert.deepEqual(await dom(t, turn(paragraph(withdrawal)), 'N05', 3, n05), { ...nDomBlank, withdrawn: true });
});

test('N06 observes conditional intake and actual observability unit price alongside the current condition reply', async t => {
  const result = projectDevIntake({ status: 'condition_not_met', intent: 'conditional', ask: null,
    requirement: { purpose: '线上告警排障', lines: [row('observability-seat', 1, ['emp'],
      { reuse: 'required', shortfall_policy: 'block' })] }, inventory: { available: 0, required: 1 },
    inquiry: { topic: 'directory_price', status: 'found', ...priceRow('observability-seat', 75000) } }, {}, null, n06);
  assert.equal(result.intent, 'conditional');
  assert.equal(result.available, 0);
  assert.equal(result.required, 1);
  assert.equal(result.reusable_status, null);
  assert.equal(result.price_sku, 'observability-seat');
  assert.equal(result.price_cents, 75000);
  assert.deepEqual(await dom(t, turn(paragraph(condition) + price('observability-seat', '750.00')), 'N06', 1, n06),
    { ...nDomBlank, condition: true, price_count: 1, price_sku: 'observability-seat', price_cents: 75000 });
});

test('N07 and N09 distinguish scoped refusal, explicit procurement denial, and policy evidence', async t => {
  const refusal = { status: 'forbidden', intent: 'start', requirement: {}, ask: { type: 'assignees', question: scope } };
  const n07Result = projectDevIntake(refusal, {}, null, n07);
  assert.equal(n07Result.status, 'forbidden');
  assert.equal(n07Result.ask, 'assignees');
  assert.equal(n07Result.empty, true);
  assert.equal(n07Result.lines, null);
  assert.deepEqual(await dom(t, turn(paragraph(scope)), 'N07', 1, n07),
    { ...nDomBlank, scope_denied: true, procurement_denied: true });
  assert.equal((await dom(t, turn(paragraph('当前身份无权办理采购。')), 'N07', 1, n07)).scope_denied, false);

  const n09Result = projectDevIntake({ ...refusal, inquiry: { topic: 'policy', status: 'found', items: [{}],
    approval_threshold: { threshold_cents: 50000 } } }, {}, null, n09);
  assert.equal(n09Result.status, 'forbidden');
  assert.equal(n09Result.policy_evidence, true);
  assert.equal(n09Result.threshold_cents, 50000);
  const explicitDenial = projectDevIntake({ ...refusal, ask: { type: 'permission' } }, {}, null, n09);
  assert.equal(explicitDenial.status, 'forbidden');
  assert.equal(explicitDenial.ask, 'permission');
  assert.deepEqual(await dom(t, turn(paragraph('当前身份无权办理采购。') + evidence), 'N09', 1, n09),
    { ...nDomBlank, procurement_denied: true, policy: true });
  assert.equal((await dom(t, turn(paragraph(scope) + evidence), 'N09', 1, n09)).procurement_denied, true);
});

test('N08 start_business describes only the exact visible button in the latest reply, not the expected route', async t => {
  const response = projectDevIntake({ status: 'not_handled', action: 'route_business', intent: 'none',
    requirement: {}, ask: null, routing: { kind: 'business', business: 'onboarding', second: null,
      can_start: true } }, {}, null, n08);
  assert.equal(response.route, 'business');
  assert.equal(response.business, 'onboarding');
  assert.equal(response.second_null, true);
  assert.equal(response.can_start, true);
  assert.deepEqual(await dom(t, turn('<p>这是入职资源的事。</p><div class="choices"><button>开始办理入职资源</button></div>'),
    'N08', 1, n08), { ...nDomBlank, start_business: 'onboarding', has_start: true, has_options: true });
  const wrong = projectDevIntake({ routing: { kind: 'business', business: 'role_change', second: 'offboarding',
    can_start: false } }, {}, null, n08);
  assert.equal(wrong.business, 'role_change');
  assert.equal(wrong.second, 'offboarding');
  assert.equal(wrong.second_null, false);
  assert.equal(wrong.can_start, false);
  assert.equal((await dom(t, turn('<button>开始办理转岗与临时权限</button>'), 'N08', 1, n08)).start_business, 'role_change');
  assert.equal((await dom(t, turn('<button>开始办理离职交接</button>'), 'N08', 1, n08)).start_business, 'offboarding');
  assert.equal((await dom(t, turn('<button>开始办理采购</button>'), 'N08', 1, n08)).start_business, null);
});

test('N10 keeps actual required/block and resolves current thread consultation on metadata handoff round', async t => {
  const input = { status: 'clarify', intent: 'conditional', ask: { type: 'purpose' },
    requirement: { lines: [row('code-seat', 1, ['emp'], { reuse: 'required', shortfall_policy: 'block' })] } };
  assert.equal(projectDevIntake(input, {}, null, n10).ask, 'purpose');
  const ready = projectDevIntake({ ...input, status: 'ready', ask: null,
    requirement: { ...input.requirement, purpose: '历史模块复用维护' } }, {}, null, n10);
  assert.equal(ready.purpose, '历史模块复用维护');
  assert.deepEqual(ready.lines, [{ item: 'code-seat', quantity: 1, people: ['emp'], reuse: 'required', shortfall_policy: 'block' }]);
  assert.equal(ready.available, null); // Seeded stock is not an observed intake field.
  const html = turn(paragraph('采购摘要')) + '<article class="turn"><section class="say" aria-label="采购咨询结果">' +
    paragraph('code-seat：可复用 2 席') + '</section></article>' + reply(paragraph('核对表单')) +
    `<article class="turn" hidden><section class="say" aria-label="采购咨询结果">${emptyReuse}</section></article>`;
  assert.equal((await dom(t, html, 'N10', 2, n10)).reusable, 'found');
  assert.equal((await dom(t, html, 'N10', 1, n10)).reusable, null);
});

test('all five SKUs and six safe person IDs remain observable, including wrong-but-known values', async t => {
  const skus = ['ci-seat', 'observability-seat', 'code-seat', 'design-seat', 'sandbox-seat'];
  const ids = ['emp', 'hr', 'lead', 'peer', 'intern', 'back_emp'];
  for (const [i, sku] of skus.entries()) {
    const actual = projectDevIntake({ requirement: { lines: [row(sku, 2, [ids[i], ids[i + 1]])] },
      inquiry: { status: 'found', topic: 'directory_price', ...priceRow(sku, 35090) } }, {}, null, n01);
    assert.equal(actual.price_sku, sku);
    assert.equal(actual.price_cents, 35090);
    assert.deepEqual(actual.lines[0].people, [ids[i], ids[i + 1]].sort());
    assert.equal((await dom(t, turn(price(sku, '350.90')), 'N01', 2, n01)).price_sku, sku);
  }
  const noDefaults = projectDevIntake({ requirement: { purpose: '测试者未授权公开的用途',
    lines: [row('private-sku', 1, ['private-person'])] }, inquiry: { status: 'found', topic: 'directory_price',
    ...priceRow('code-seat', 120000), items: [priceRow('code-seat', 120000), priceRow('ci-seat', 22000)] } }, { intake_key: key }, null, n01);
  assert.equal(noDefaults.purpose, null);
  assert.equal(noDefaults.lines[0].item, null);
  assert.deepEqual(noDefaults.lines[0].people, [null]);
  assert.equal(noDefaults.price_sku, null);
  assert.equal(noDefaults.price_cents, null);
  assert.equal(noDefaults.same_key, false);
});

test('old replies, user echo, hidden content, and non-replies do not contaminate the latest N observation', async t => {
  const bait = price('code-seat', '1,200.00') + paragraph(emptyReuse) + paragraph(scope) + paragraph(conflict) +
    paragraph(condition) + paragraph(withdrawal) + evidence + '<button>开始办理入职资源</button>';
  const html = turn(bait, '旧请求') + user(paragraph('新的请求') + bait) + reply('<p>你好。</p>') +
    reply(bait, 'hidden') + reply(bait, 'aria-label="无关流程"') +
    `<article class="turn step"><div class="say">${bait}</div></article>`;
  assert.deepEqual(await dom(t, html, 'N08', 1, n08, '新的请求'), nDomBlank);
  const visibleStart = turn('<button>开始办理入职资源</button>');
  const hiddenUser = '<article class="turn me" hidden><div class="say"><p>隐藏回显</p></div></article>';
  const trailing = reply(bait, 'hidden') + reply(bait, 'aria-label="无关流程"') +
    `<article class="turn step"><div class="say">${bait}</div></article>` + hiddenUser;
  assert.deepEqual(await dom(t, visibleStart + trailing, 'N08', 1, n08, '新的请求'),
    { ...nDomBlank, start_business: 'onboarding', has_start: true });
  assert.deepEqual(await dom(t, turn(bait) + user(paragraph('尚无回复')), 'N05', 2, n05), nDomBlank);
  assert.deepEqual(await dom(t, turn(bait, '旧请求'), 'N05', 2, n05, '新的请求'), nDomBlank);
  assert.deepEqual(await dom(t, turn(`<div hidden>${bait}</div><p>你好。</p>`), 'N08', 1, n08), nDomBlank);
});

test('dev projection activates only bounded N sends; reload, preview, and legacy use existing contracts', () => {
  for (const [i, rounds] of [3, 3, 2, 2, 3, 1, 1, 1, 1, 2].entries()) {
    const case_id = `N${String(i + 1).padStart(2, '0')}`;
    const projection = config(null, rounds);
    const cmd = { op: 'send', case_id, round: rounds, projection };
    assert.equal(devSendProjection(cmd), projection);
    assert.equal(devSendProjection({ ...cmd, round: rounds + 1 }), null);
    assert.equal(devSendProjection({ ...cmd, round: 0 }), null);
    assert.equal(devSendProjection({ ...cmd, projection: undefined }), null);
    assert.equal(devSendProjection({ ...cmd, op: 'reload' }), null);
    assert.equal(devSendProjection({ ...cmd, op: 'preview' }), null);
  }
  assert.equal(devSendProjection({ op: 'send', case_id: 'L03', round: 1, projection: n01 }), null);
  assert.equal(devSendProjection({ op: 'send', case_id: 'N11', round: 1, projection: n01 }), null);
});

const capabilities = '/v1/workspace/capabilities';
const writePath = `/v1/assistant/conversations/${key}/turns`;

async function networkFixture(t) {
  const incoming = new Map();
  const server = createServer((req, res) => {
    if (req.url === '/') {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.end('<main>DOM ready</main>');
      return;
    }
    const started = incoming.get(req.url);
    if (started) started(res);
    else { res.statusCode = 404; res.end(); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve, reject) => server.close(err => err ? reject(err) : resolve()));
  });
  const context = await browser.newContext();
  t.after(() => context.close());
  const view = await context.newPage();
  const origin = `http://127.0.0.1:${server.address().port}`;
  const pending = new Set(), calls = new Map(), visited = [];
  let lifecycle = null;
  view.on('framenavigated', frame => { if (frame === view.mainFrame()) visited.push(frame.url()); });
  view.on('request', req => {
    if (!req.url().startsWith(`${origin}/v1/`)) return;
    pending.add(req);
    calls.set(req, { method: req.method(), path: new URL(req.url()).pathname, status: 0, result: null });
  });
  view.on('response', res => {
    const call = calls.get(res.request());
    if (call) call.status = res.status();
  });
  view.on('requestfinished', req => pending.delete(req));
  view.on('requestfailed', req => {
    pending.delete(req);
    const call = calls.get(req);
    if (call) recordRequestFailure(call, req.failure()?.errorText ?? null, lifecycle);
  });
  await view.goto(origin);
  const send = (path, method = 'GET') => view.evaluate(({ path, method }) => {
    void fetch(path, { method }).catch(() => {});
  }, { path, method });
  async function hold(path, method) {
    const started = Promise.withResolvers();
    incoming.set(path, started.resolve);
    await send(path, method);
    return started.promise;
  }
  async function teardown(graceMs, navigationView = view) {
    lifecycle = 'teardown';
    try { await closeObservedContext(navigationView, context, pending, graceMs); }
    finally { lifecycle = null; }
  }
  return { view, pending, calls, visited, hold, send, teardown };
}

test('post-DOM drain records a late capabilities 200 and waits for tasks and requests added while draining', { timeout: 12000 }, async t => {
  const { view, pending, calls, hold } = await networkFixture(t);
  assert.equal(await view.locator('main').innerText(), 'DOM ready');
  assert.equal(pending.size, 0);
  const first = await hold(capabilities);
  const projection = Promise.withResolvers();
  const projections = [projection.promise];
  let finished = false;
  const drained = drainInFlight(pending, projections).then(ok => { finished = true; return ok; });
  first.end('{}');
  const added = await hold('/v1/identity');
  const nextProjection = Promise.withResolvers();
  projections.push(nextProjection.promise);
  projection.resolve();
  assert.equal(finished, false);
  assert.equal([...calls.values()].at(-1).status, 0);
  added.end('{}');
  nextProjection.resolve();
  assert.equal(await drained, true);
  assert.equal(pending.size, 0);
  assert.deepEqual([...calls.values()].map(call => call.status), [200, 200]);
});

test('teardown lets a held capabilities GET finish naturally without navigating', { timeout: 12000 }, async t => {
  const fixture = await networkFixture(t);
  const held = await fixture.hold(capabilities);
  const closed = fixture.teardown(500);
  held.end('{}');
  await closed;
  assert.equal(fixture.pending.size, 0);
  assert.deepEqual([...fixture.calls.values()], [{ method: 'GET', path: capabilities, status: 200, result: null }]);
  assert.equal(fixture.visited.includes('about:blank'), false);
});

test('teardown receives a real capabilities ERR_ABORTED while the blank navigation is still observed', { timeout: 12000 }, async t => {
  const fixture = await networkFixture(t);
  const intercepted = Promise.withResolvers();
  const release = Promise.withResolvers();
  await fixture.view.route(`**${capabilities}`, async route => {
    intercepted.resolve();
    await release.promise;
    await route.abort('aborted');
  });
  await fixture.send(capabilities);
  await intercepted.promise;
  // Edge can detach the old request at commit without reporting a terminal
  // event. Release a real network abort at the navigation boundary while the
  // old document is observable, then perform the actual blank navigation.
  await fixture.teardown(30, {
    isClosed: () => fixture.view.isClosed(),
    goto: async (url, options) => {
      const failed = fixture.view.waitForEvent('requestfailed', req => new URL(req.url()).pathname === capabilities);
      release.resolve();
      await failed;
      return fixture.view.goto(url, options);
    },
  });
  assert.equal(fixture.visited.includes('about:blank'), true);
  assert.equal(fixture.pending.size, 0);
  assert.deepEqual([...fixture.calls.values()], [{ method: 'GET', path: capabilities, status: 0, result: null,
    error: 'net::ERR_ABORTED', aborted: true, lifecycle: 'teardown' }]);
});

test('a real connection reset during teardown is not an expected abort', { timeout: 12000 }, async t => {
  const fixture = await networkFixture(t);
  const intercepted = Promise.withResolvers();
  const release = Promise.withResolvers();
  await fixture.view.route(`**${capabilities}`, async route => {
    intercepted.resolve();
    await release.promise;
    await route.abort('connectionreset');
  });
  await fixture.send(capabilities);
  await intercepted.promise;
  const closed = fixture.teardown(500);
  release.resolve();
  await closed;
  assert.equal(fixture.visited.includes('about:blank'), false);
  assert.deepEqual([...fixture.calls.values()], [{ method: 'GET', path: capabilities, status: 0, result: null,
    error: 'net::ERR_CONNECTION_RESET', aborted: false, lifecycle: null }]);
});

test('pending requests and projection tasks time out without altering wire evidence', { timeout: 12000 }, async t => {
  const fixture = await networkFixture(t);
  await fixture.hold(capabilities);
  assert.equal(await drainInFlight(fixture.pending, [], 30), false);
  assert.equal(fixture.pending.size, 1);
  assert.deepEqual([...fixture.calls.values()], [{ method: 'GET', path: capabilities, status: 0, result: null }]);
  assert.equal(await drainInFlight(new Set(), [new Promise(() => {})], 30), false);
});

test('teardown never navigates with an outstanding business POST, even alongside capabilities GET', { timeout: 12000 }, async t => {
  const fixture = await networkFixture(t);
  await fixture.hold(capabilities);
  await fixture.hold(writePath, 'POST');
  assert.equal(await drainInFlight(fixture.pending, [], 30), false);
  await fixture.teardown(30);
  assert.equal(fixture.visited.includes('about:blank'), false);
  const write = [...fixture.calls.values()].find(call => call.method === 'POST');
  assert.equal(write.path, writePath);
  assert.equal(write.status, 0);
  assert.notEqual(write.aborted, true);
  assert.equal(write.lifecycle ?? null, null);
});

test('a context close error does not manufacture a terminal event or a lifecycle abort', async () => {
  const call = { method: 'GET', path: capabilities, status: 0, result: null };
  const pending = new Set([{ method: () => 'GET', url: () => `http://127.0.0.1${capabilities}` }]);
  const steps = [];
  const view = { isClosed: () => false, goto: async (url, options) => {
    steps.push({ url, options });
    throw new Error('navigation failed');
  } };
  const context = { close: async () => { steps.push('close'); throw new Error('context close failed'); } };
  await assert.rejects(closeObservedContext(view, context, pending, 1), /context close failed/);
  assert.deepEqual(steps, [{ url: 'about:blank', options: { waitUntil: 'commit', timeout: 1500 } }, 'close']);
  assert.equal(pending.size, 1);
  assert.deepEqual(call, { method: 'GET', path: capabilities, status: 0, result: null });
});
