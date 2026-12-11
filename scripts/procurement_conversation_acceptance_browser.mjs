// JSON-line control channel. All business actions are performed on the real page.
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';

const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
const hash = text => createHash('sha256').update(text).digest('hex');
let browser, origin, entry, context, page, bundle;
let calls = [], pending = new Set(), tasks = [], errors = 0, external = 0;
const byRequest = new WeakMap();
const button = name => page.getByRole('button', { name, exact: true });
const visible = locator => locator.filter({ visible: true });
const entryInput = () => page.getByRole('textbox', { name: /直接说要办的事|采购咨询或办理/ });
const threadInput = () => page.getByRole('textbox', { name: '描述需求', exact: true });
const proposal = () => page.getByRole('region', { name: '方案区', exact: true });
const confirmation = () => visible(page.getByRole('button', { name: /^确认并提交(?:版本 \d+)?$/ })).first();
const draft = () => page.getByRole('region', { name: '采购方案编辑', exact: true });
const ready = locator => locator.waitFor({ state: 'visible', timeout: 6500 });
const localPath = object => new URL(object.url()).pathname;
const isApi = req => new URL(req.url()).origin === origin && localPath(req).startsWith('/v1/');
const CAPABILITIES = '/v1/workspace/capabilities';
const CONVERSATIONS = '/v1/assistant/conversations';
const detailReceipts = new WeakMap();
const createdSids = new WeakMap();

export function recordRequestFailure(call, error, lifecycle = null) {
  call.error = error;
  call.aborted = call.path === CAPABILITIES && error === 'net::ERR_ABORTED';
  call.lifecycle = call.aborted ? lifecycle : null;
}
let lifecycle = null;
async function inLifecycle(name, callback) {
  lifecycle = name;
  try { return await callback(); } finally { lifecycle = null; }
}
async function waitForPending(requests, deadline) {
  while (requests.size) {
    const remaining = deadline - performance.now();
    if (remaining <= 0) return false;
    await delay(Math.min(15, remaining));
  }
  return true;
}

export async function drainInFlight(requests, projections, timeoutMs = 2000) {
  const deadline = performance.now() + timeoutMs;
  let completed = 0;
  // A response can enqueue a projection, and another request can start while
  // those response bodies are being read. Recheck both under one deadline.
  while (requests.size || completed < projections.length) {
    if (requests.size && !await waitForPending(requests, deadline)) return false;
    const count = projections.length;
    if (count === completed) continue;
    const remaining = deadline - performance.now();
    if (remaining <= 0) return false;
    const timer = new AbortController();
    try {
      const ready = await Promise.race([
        Promise.all(projections.slice(completed, count)).then(() => true),
        delay(remaining, false, { signal: timer.signal }),
      ]);
      if (!ready) return false;
    } finally { timer.abort(); }
    completed = count;
  }
  return true;
}

export async function closeObservedContext(view, owningContext, requests, graceMs = 500) {
  try {
    if (view && !view.isClosed() && requests.size) {
      await waitForPending(requests, performance.now() + graceMs);
      if (!view.isClosed() && requests.size && [...requests].every(req =>
        req.method() === 'GET' && localPath(req) === CAPABILITIES)) {
        // Leave the page while the lifecycle label and listeners are still
        // active, so Chromium can report the actual response or cancellation.
        await view.goto('about:blank', { waitUntil: 'commit', timeout: 1500 }).catch(() => {});
        await waitForPending(requests, performance.now() + graceMs);
      }
    }
  } finally { await owningContext.close(); }
}

async function closePage() {
  try {
    if (context) await closeObservedContext(page, context, pending);
  } finally { context = page = null; }
}
const known = value => typeof value === 'string' && /^[a-z0-9_:-]{1,100}$/i.test(value) ? value : null;
const uuid = value => typeof value === 'string' && /^[a-f0-9-]{36}$/.test(value) ? value : null;
const allow = (value, values) => values.includes(value) ? value : null;

export function projectAssistantResult(path, body) {
  const result = { mode: known(body.mode), status: known(body.status), reason: known(body.reason ?? body.result?.reason),
    detail: known(body.detail), decision: known(body.result?.decision?.candidate?.action ?? body.result?.decision?.kind),
    total_cents: Number.isInteger(body.total_cents) ? body.total_cents : null,
    budget_cents: Number.isInteger(body.budget_cents) ? body.budget_cents : null,
    excess_cents: Number.isInteger(body.excess_cents) ? body.excess_cents : null,
    model_calls: Number.isInteger(body.usage?.model_calls) ? body.usage.model_calls : null,
    tool_calls: Number.isInteger(body.usage?.tool_calls) ? body.usage.tool_calls : null };
  const unified = path === '/v1/assistant/procurement-intake';
  if (unified || path === '/v1/assistant/inquiries') {
    const inquiry = unified ? body.inquiry : body;
    result.action = unified ? allow(body.action, ['inquiry', 'reply', 'routing']) : null;
    result.inquiry = {
      topic: allow(inquiry?.topic, ['directory_price', 'policy', 'reusable_license']),
      status: allow(inquiry?.status, ['found', 'empty', 'incomplete', 'unavailable', 'denied', 'forbidden']),
      next_action: allow(inquiry?.next_action, ['ask', 'none']),
    };
  }
  return result;
}

const INTAKE = '/v1/assistant/procurement-intake';
const extendedRounds = { L03: 3, L04: 3, L05: 1, L06: 1 };
let extended = null, activeDevProjection = null, previousKey = null;
const bounded = value => Number.isSafeInteger(value) && value >= 0 && value <= 2 ** 31 - 1 ? value : null;

export function projectExtendedIntake(body, request, priorKey) {
  const requirement = body.requirement;
  const rawLines = requirement?.lines;
  const lines = Array.isArray(rawLines) && rawLines.length <= 2 ? rawLines.map(line => ({
    item: allow(line?.item_id, ['design-seat', 'ci-seat']),
    quantity: bounded(line?.quantity),
    people: Array.isArray(line?.assignee_ids) && line.assignee_ids.length <= 2
      ? line.assignee_ids.map(id => allow(id, ['emp', 'intern', 'peer'])).sort() : null,
  })) : null;
  const price = body.inquiry;
  const items = Array.isArray(price?.items) ? price.items : [];
  const design = items.length === 1 ? items[0] : items.length === 0 && price?.item ? price : null;
  return {
    status: allow(body.status, ['ready', 'clarify', 'not_handled', 'condition_not_met']),
    action: allow(body.action, ['start_procurement', 'reply', 'route_business']),
    intent: allow(body.intent, ['none', 'start', 'withdrawn']),
    ask: body.ask === null ? 'none' : allow(body.ask?.type, ['purpose']),
    empty: !!requirement && Object.keys(requirement).length === 0,
    purpose: !requirement?.purpose ? 'none' : allow(requirement.purpose, ['视觉联调验收', '持续集成验证']),
    lines,
    has_key: uuid(body.intake_key) !== null,
    same_key: priorKey !== null && uuid(request?.intake_key) === priorKey,
    topic: allow(price?.topic, ['policy', 'directory_price']),
    found: price?.status === 'found',
    price_cents: design?.item?.item_id === 'design-seat' ? bounded(design.unit_price_cents) : null,
    policy_evidence: price?.topic === 'policy' && items.length > 0,
    threshold_cents: bounded(price?.approval_threshold?.threshold_cents),
    route: allow(body.routing?.kind, ['business']),
    business: allow(body.routing?.business, ['offboarding']),
    second_null: body.routing?.second === null,
    can_start: typeof body.routing?.can_start === 'boolean' ? body.routing.can_start : null,
    available: bounded(body.inventory?.available), required: bounded(body.inventory?.required),
    conflict: body.reply === '本轮采购操作相互冲突，本轮未更改采购需求。请确认要保留哪项操作。',
  };
}

const DEV_N_ID = /^N(?:0[1-9]|10)$/;
const SKUS = ['ci-seat', 'observability-seat', 'code-seat', 'design-seat', 'sandbox-seat'];
const PEOPLE = ['emp', 'hr', 'lead', 'peer', 'intern', 'back_emp'];
const BUSINESS_LABELS = { onboarding: '入职资源', offboarding: '离职交接', role_change: '转岗与临时权限' };
const BUSINESSES = Object.keys(BUSINESS_LABELS);
const INQUIRY_STATUSES = ['found', 'empty', 'incomplete', 'unavailable', 'denied', 'forbidden'];

// The Python dev bank supplies bounds and safe purpose labels. Inquiry expectations
// (including SKU and price), status, inventory and route metadata are not defaults.
export function devSendProjection({ op, case_id, round, projection }) {
  if (op !== 'send' || !DEV_N_ID.test(case_id) || !Number.isInteger(round) || round < 1 ||
      !Number.isInteger(projection?.send_bounds?.[1]) || round > projection.send_bounds[1] ||
      !Array.isArray(projection.purposes) ||
      ![1, 2].includes(projection.max_lines) || ![1, 2].includes(projection.max_people_per_line)) return null;
  return projection;
}

export function projectDevIntake(body, request, priorKey, projection) {
  const requirement = body.requirement;
  const rawLines = requirement?.lines;
  const lines = Array.isArray(rawLines) && rawLines.length <= projection.max_lines ? rawLines.map(line => ({
    item: allow(line?.item_id, SKUS),
    quantity: bounded(line?.quantity),
    people: Array.isArray(line?.assignee_ids) && line.assignee_ids.length <= projection.max_people_per_line
      ? line.assignee_ids.map(id => allow(id, PEOPLE)).sort() : null,
    reuse: allow(line?.reuse, ['preferred', 'required']),
    shortfall_policy: allow(line?.shortfall_policy, ['unspecified', 'block', 'topup_fill', 'topup_fixed']),
  })) : null;
  const inquiry = body.inquiry;
  const items = Array.isArray(inquiry?.items) ? inquiry.items : null;
  const topic = allow(inquiry?.topic, ['policy', 'directory_price', 'reusable_license']);
  const inquiryStatus = allow(inquiry?.status, INQUIRY_STATUSES);
  // Match the rendered API format: when items is present, a multi-product (or
  // empty) array cannot be scored as one particular SKU's successful inquiry.
  const price = topic === 'directory_price' && inquiryStatus === 'found'
    ? items ? (items.length === 1 ? items[0] : null) : inquiry : null;
  const priceSku = allow(price?.item?.item_id, SKUS);
  const prior = uuid(priorKey);
  return {
    status: allow(body.status, ['ready', 'clarify', 'not_handled', 'condition_not_met', 'forbidden', 'unavailable']),
    action: allow(body.action, ['start_procurement', 'reply', 'route_business', 'inquiry', 'forbidden', 'condition_not_met', 'unavailable']),
    intent: allow(body.intent, ['none', 'start', 'withdrawn', 'conditional']),
    ask: body.ask === null ? 'none' : allow(body.ask?.type,
      ['purpose', 'assignees', 'item', 'quantity', 'line', 'budget', 'restart', 'condition', 'permission']),
    empty: !!requirement && Object.keys(requirement).length === 0,
    purpose: !requirement?.purpose ? 'none' : allow(requirement.purpose, projection.purposes),
    budget_cents: bounded(requirement?.budget_cents),
    lines,
    has_key: uuid(body.intake_key) !== null,
    same_key: prior !== null && uuid(request?.intake_key) === prior,
    topic,
    found: inquiryStatus === 'found',
    inquiry_status: inquiryStatus,
    price_sku: priceSku,
    price_cents: priceSku ? bounded(price.unit_price_cents) : null,
    policy_evidence: topic === 'policy' && (items?.length ?? 0) > 0,
    threshold_cents: bounded(inquiry?.approval_threshold?.threshold_cents),
    reusable_status: topic === 'reusable_license' ? inquiryStatus : null,
    reusable_items: topic === 'reusable_license' && items && items.length <= SKUS.length
      ? items.map(row => ({ item: allow(row?.item_id, SKUS), available: bounded(row?.available) })) : null,
    route: allow(body.routing?.kind, ['business', 'elsewhere', 'clarify']),
    business: allow(body.routing?.business, BUSINESSES),
    second: allow(body.routing?.second, BUSINESSES),
    second_null: body.routing?.second === null,
    can_start: typeof body.routing?.can_start === 'boolean' ? body.routing.can_start : null,
    available: bounded(body.inventory?.available), required: bounded(body.inventory?.required),
    conflict: body.reply === '本轮采购操作相互冲突，本轮未更改采购需求。请确认要保留哪项操作。',
  };
}

const PRICE_LINE = /（([a-z-]+)）目录单价 ¥([\d,]+)\.(\d{2})；/g;
const REUSE_LINE = /^([a-z-]+)：可复用 (\d+) 席$/;

async function devDom(view, projection, round, sentText) {
  const lastUser = visible(view.locator('article.turn.me')).last();
  const userText = lastUser.locator(':scope > .say > p').first();
  const matchesSend = sentText === undefined || (await userText.isVisible() &&
    (await userText.innerText()).trim() === sentText.trim());
  const replies = lastUser.locator('xpath=following-sibling::article[not(@aria-label)]')
    .and(view.locator('article.turn:not(.me):not(.step)'));
  let scoped = visible(replies.locator(':scope > .say')).last();
  const handoff = round === projection.handoff_round ||
    (projection.handoff_on_final_send && round === projection.send_bounds[1]);
  if (matchesSend && handoff) {
    // A persisted thread may have a summary and a distinct consultation for
    // the same user turn. Unlike the legacy L03 rule, use its semantic region,
    // not the price text we hope to find there.
    const consultation = visible(replies.locator(':scope > .say[aria-label="采购咨询结果"]')).last();
    if (await consultation.count()) scoped = consultation;
  }
  const texts = matchesSend ? await scoped.allInnerTexts() : [];
  const text = texts[0] ?? '';
  const paragraphs = texts.length ? await visible(scoped.locator('p')).allInnerTexts() : [];
  const prices = paragraphs.flatMap(p => [...p.matchAll(PRICE_LINE)].map(match => ({
    sku: allow(match[1], SKUS),
    cents: bounded(Number(match[2].replaceAll(',', '')) * 100 + Number(match[3])),
  })));
  const empty = paragraphs.some(p => p.trim() === '当前可见范围内没有可复用席位。');
  const found = paragraphs.some(p => SKUS.includes(p.trim().match(REUSE_LINE)?.[1]));
  const hasButton = async (name, exact = false) => texts.length > 0 &&
    (await visible(scoped.getByRole('button', { name, exact })).count()) > 0;
  const startBusinesses = [];
  for (const [business, label] of Object.entries(BUSINESS_LABELS)) {
    if (await hasButton(`开始办理${label}`, true)) startBusinesses.push(business);
  }
  const scopeDenied = /名单[^。！？\n]{0,60}(?:未能[^。！？\n]{0,30}匹配|不在[^。！？\n]{0,16}范围)/.test(text);
  return {
    price_count: Math.min(prices.length, 2),
    price_sku: prices.length === 1 ? prices[0].sku : null,
    price_cents: prices.length === 1 && prices[0].sku !== null ? prices[0].cents : null,
    policy: /当前生效的采购审批门槛/.test(text) || await hasButton('查看原文段落', true),
    purpose_prompt: /用途|用来|做什么/.test(text),
    conflict: text.includes('本轮采购操作相互冲突，本轮未更改采购需求'),
    withdrawn: text.includes('采购办理已暂停。本轮未创建或更改采购申请。'),
    condition: text.includes('可复用席位不足，未开始办理。'),
    denied: /这是(?:入职资源|离职交接|转岗与临时权限)的事，当前身份无权办理。/.test(text),
    has_start: await hasButton(/开始办理/),
    has_options: texts.length > 0 && (await visible(scoped.locator('.choices button')).count()) > 0,
    reusable: empty === found ? null : empty ? 'empty' : 'found',
    scope_denied: scopeDenied,
    procurement_denied: scopeDenied || /当前身份无权办理(?:本次)?采购/.test(text),
    start_business: startBusinesses.length === 1 ? startBusinesses[0] : null,
  };
}

export async function extendedDom(view, caseId, round, projection, sentText) {
  if (DEV_N_ID.test(caseId)) return projection ? devDom(view, projection, round, sentText) : null;
  const { users } = conversationLocators(view);
  const near = users.last().locator('xpath=following-sibling::article[not(@aria-label)]');
  const replies = near.and(view.locator('article.turn:not(.me):not(.step)'));
  const handoff = caseId === 'L03' && round === 3;
  const scoped = visible(handoff ? replies.filter({ has: view.locator('p', { hasText: /目录单价/ }) }) : replies);
  const nodes = await scoped.all();
  const text = (await scoped.allInnerTexts()).join('\n');
  const prices = nodes.length ? (await scoped.locator('p').allInnerTexts()).flatMap(p => {
    const match = p.match(/（design-seat）目录单价 ¥([\d,]+)\.(\d{2})；/);
    return match ? [bounded(Number(match[1].replaceAll(',', '')) * 100 + Number(match[2]))] : [];
  }) : [];
  const policy = /当前生效的采购审批门槛/.test(text) || await scoped.getByRole('button', { name: '查看原文段落', exact: true }).count() > 0;
  const together = phrase => nodes.length === 1 && text.includes(phrase);
  return {
    price_count: Math.min(prices.length, 2), price_cents: prices.length === 1 ? prices[0] : null,
    policy: nodes.length === 1 && policy,
    purpose_prompt: /用途|用来|做什么/.test(text),
    conflict: together('本轮采购操作相互冲突，本轮未更改采购需求'),
    withdrawn: together('采购办理已暂停。本轮未创建或更改采购申请。'),
    condition: together('可复用席位不足，未开始办理。'),
    denied: together('这是离职交接的事，当前身份无权办理。'),
    has_start: await scoped.getByRole('button', { name: /开始办理/ }).count() > 0,
    has_options: await scoped.locator('.choices button').count() > 0,
  };
}

async function login(actor, fragment) {
  if (context) await inLifecycle('role-switch', closePage);
  context = await browser.newContext({ viewport: { width: 1440, height: 980 } });
  page = await context.newPage();
  page.setDefaultTimeout(6500);
  page.on('pageerror', () => errors++);
  page.on('request', req => {
    if (/^https?:/.test(req.url()) && new URL(req.url()).origin !== origin) external++;
    if (isApi(req)) {
      pending.add(req);
      const call = { method: req.method(), path: localPath(req), status: 0, result: null };
      byRequest.set(req, call);
      calls.push(call);
    }
  });
  page.on('requestfailed', req => {
    pending.delete(req);
    const call = byRequest.get(req);
    if (call) recordRequestFailure(call, req.failure()?.errorText ?? null, lifecycle);
  });
  page.on('requestfinished', req => pending.delete(req));
  page.on('response', res => {
    const call = byRequest.get(res.request());
    if (!call) return;
    call.status = res.status();
    if (call.method === 'GET') {
      const sid = uuid(call.path.startsWith(`${CONVERSATIONS}/`) && call.path.slice(CONVERSATIONS.length + 1));
      if (sid && call.status === 200) {
        tasks.push(res.json().then(body => detailReceipts.set(call, uuid(body?.id))).catch(() => {}));
      }
      return;
    }
    if (!/^\/v1\/assistant\//.test(call.path)) return;
    const observation = extended, projection = activeDevProjection;
    tasks.push(res.json().then(body => {
      call.result = projectAssistantResult(call.path, body);
      if (call.path === CONVERSATIONS && call.method === 'POST') createdSids.set(call, uuid(body?.id));
      if (observation && call.path === INTAKE && call.method === 'POST') {
        const request = res.request().postDataJSON();
        const projected = projection
          ? projectDevIntake(body, request, previousKey, projection)
          : projectExtendedIntake(body, request, previousKey);
        observation.responses.push({ ...projected, http_status: call.status });
        if (projected.has_key) previousKey = body.intake_key;
      }
    }).catch(() => {}));
  });
  const asset = page.waitForResponse(r => localPath(r) === entry, { timeout: 12000 });
  const html = await page.goto(`${origin}/approvals#${fragment}`);
  if (html?.status() !== 200) throw new Error('html');
  const js = await asset;
  if (js.status() !== 200) throw new Error('bundle');
  bundle = hash(await js.body());
  await authenticate(page, actor);
}

export async function authenticate(view, actor) {
  await view.locator('#credential').fill(actor);
  await Promise.all([
    view.waitForResponse(r => localPath(r) === CAPABILITIES && r.status() === 200),
    ready(view.locator('[data-capabilities-ready="true"]')),
    view.getByRole('button', { name: '进入工作台', exact: true }).click(),
  ]);
}

// Wait until the UI action and requests it cascaded into (save, investigate, reload) settle.
async function settle() {
  let idle = 0, size = -1;
  for (let i = 0; i < 450; i++) {
    await new Promise(resolve => setTimeout(resolve, 100));
    if (!pending.size && size === calls.length && ++idle >= 4) break;
    if (pending.size || size !== calls.length) idle = 0;
    size = calls.length;
    if (i === 449) throw new Error('unsettled');
  }
  await Promise.all(tasks);
}

async function waitForEntryAction() {
  await page.locator('.start[aria-busy="true"]').waitFor({ state: 'hidden', timeout: 45000 });
}

async function checkCreatedThread(creation) {
  const sid = createdSids.get(creation) ?? null;
  if (!sid) return false;
  try {
    await page.waitForURL(url => url.hash === `#/assistant/${sid}`, { timeout: 6500 });
    await ready(page.locator(`form[data-conversation-id="${sid}"]`).getByRole('textbox', { name: '描述需求', exact: true }));
    await entryInput().waitFor({ state: 'hidden', timeout: 6500 });
  } catch { return false; }
  if (!await drainInFlight(pending, tasks)) return false;
  return calls.slice(calls.indexOf(creation) + 1).some(call =>
    call.method === 'GET' && call.path === `${CONVERSATIONS}/${sid}` &&
    call.status === 200 && detailReceipts.get(call) === sid);
}

function conversationLocators(view) {
  const users = visible(view.locator('article.turn.me'));
  // The workflow card also has .turn/.say, but is not a chat reply.
  const replies = visible(users.last().locator('xpath=following-sibling::article[not(@aria-label)]')
    .and(view.locator('article.turn:not(.me):not(.step)')).locator(':scope > .say'));
  const advice = visible(view.getByRole('region', { name: '采购办理建议', exact: true }));
  const choices = visible(replies.locator('[data-testid="explanation-ask"]')
    .or(advice.locator('[data-ask-type]')));
  const notices = visible(view.locator('.conv-notice, .start > [role="status"]')
    .or(users.last().getByRole('alert')));
  return { users, replies, advice, choices, notices };
}

export async function readConversation(view) {
  const { users, replies, advice, choices, notices } = conversationLocators(view);
  const texts = async locator => (await locator.allInnerTexts()).map(text => text.trim()).filter(Boolean);
  const chat_messages = await texts(replies);
  const guidance = [...new Set([
    ...await texts(visible(advice.locator('.ask,.suggest-note.need,[role="status"],[role="alert"]'))),
    ...await texts(notices),
  ])];
  const local = await Promise.all((await choices.all()).map(async box => ({
    type: await box.getAttribute('data-ask-type'),
    choices: await texts(visible(box.getByRole('button').and(box.locator('button:enabled')))),
  })));
  return { user_turns: await users.count(), chat_messages, guidance, local,
    messages: [...new Set([...chat_messages, ...guidance])],
    assistant_text: [...chat_messages, ...guidance, ...await texts(advice)].join('\n') };
}

export function displayedBudgetCents(paragraphs) {
  const values = paragraphs.flatMap(text => {
    const match = text.trim().match(/^(?:本次预算上限\s+|本次新增支付上限：\s*)¥([\d,]+)\.(\d{2})$/);
    return match ? [Number(match[1].replaceAll(',', '')) * 100 + Number(match[2])] : [];
  });
  return values.length && values.every(value => Number.isSafeInteger(value) && value === values[0])
    ? values[0] : null;
}

async function state() {
  const fields = await visible(draft().locator('fieldset')).evaluateAll(nodes => nodes.map(n => ({
    item: n.querySelector('select:not([multiple])')?.value ?? '',
    quantity: n.querySelector('input[type=number]')?.value ?? '',
    people: [...(n.querySelector('select[multiple]')?.selectedOptions ?? [])].map(o => o.value).sort(),
  })));
  const input = draft().getByLabel('采购用途', { exact: true });
  const scope = await visible(page.locator('.conv-notice,.conv-main,.procurement-panel article,[aria-label="查证结果"], [aria-label="采购办理建议"], [aria-label="方案区"], [aria-label="已保存采购草稿"], [role="alert"], [role="status"]')).allInnerTexts();
  const conversation = await readConversation(page);
  const route = new URL(page.url()).hash;
  const linked = page.getByRole('link', { name: '打开申请详情', exact: true });
  const readText = (await visible(page.locator('main, [role="main"]')).last().innerText({ timeout: 200 }).catch(() => ''));
  const text = [...scope, readText, ...(await visible(page.locator('p')).allInnerTexts())].join('\n');
  const decision = await visible(page.locator('.procurement-panel article, [aria-label="方案区"]')).allInnerTexts();
  const budget = await visible(page.locator('[aria-label="已保存采购草稿"] p, [aria-label="采购办理建议"] p')).allInnerTexts();
  return { sid: uuid(route.match(/^#\/assistant\/([^/]+)$/)?.[1]),
    budget_cents: displayedBudgetCents(budget),
    request: uuid((await linked.first().getAttribute('href', { timeout: 250 }).catch(() => ''))?.split('/').at(-1)),
    fields, purpose: await input.isVisible() ? await input.inputValue() : null, text,
    ...conversation, assistant_text: [conversation.assistant_text, ...decision].join('\n'),
    proposal: await proposal().isVisible(), can_submit: await confirmation().isVisible() && await confirmation().isEnabled(),
    entry: await entryInput().isVisible(), bundle, errors, external };
}

async function action(cmd, nSend = null) {
  switch (cmd.op) {
    case 'open': await login(cmd.actor, '/assistant'); await ready(entryInput()); break;
    case 'switch-role': {
      await inLifecycle('role-switch', async () => {
        await button('退出').click();
        await ready(page.locator('#credential'));
      });
      await authenticate(page, cmd.actor);
      if (new URL(page.url()).hash !== '#/assistant') {
        await page.getByRole('group', { name: '切换界面' }).getByRole('button', { name: '办事助手', exact: true }).click();
      }
      await ready(entryInput());
      await ready(page.locator('.account').getByText(cmd.actor, { exact: true }));
      break;
    }
    case 'teardown': await inLifecycle('teardown', closePage); break;
    case 'send': {
      const start = await entryInput().isVisible();
      if (nSend) {
        nSend.start = start;
        nSend.userTurns = await conversationLocators(page).users.count();
      }
      const box = start ? entryInput() : threadInput();
      await box.fill(cmd.text);
      await button(start ? '发送' : '发送并查证').click();
      if (start) await waitForEntryAction();
      break;
    }
    case 'choose': await conversationLocators(page).choices.getByRole('button', { name: cmd.label, exact: true }).first().click(); break;
    case 'draft': {
      if (!await draft().isVisible()) {
        const edit = visible(page.getByRole('button', { name: /编辑草稿|修改草稿|填写采购|打开草稿/ })).first();
        if (!cmd.optional || await edit.isVisible()) await edit.click();
      }
      break;
    }
    case 'save': await button('保存采购草稿').click(); break;
    case 'preview': {
      const ctrl = visible(page.getByRole('button', { name: /按此建议生成办理单|取得报价并预[览演]新方案|获取报价并预览新方案|取得报价并生成/ }));
      await ctrl.first().click();
      break;
    }
    case 'submit': await confirmation().click(); break;
    case 'reload': {
      if (!uuid(cmd.sid) || new URL(page.url()).hash !== `#/assistant/${cmd.sid}`) {
        throw new Error('wrong conversation before reload');
      }
      const html = await inLifecycle('reload', () => page.reload());
      if (html?.status() !== 200) throw new Error('reload');
      await authenticate(page, cmd.actor);
      const target = `#/assistant/${cmd.sid}`;
      if (new URL(page.url()).hash !== target) await page.goto(`${origin}/approvals${target}`);
      await ready(threadInput());
      if (new URL(page.url()).hash !== target) throw new Error('wrong conversation after reload');
      break;
    }
    case 'approve': case 'observe': {
      await login(cmd.actor, '/workspace/procurement');
      const panel = page.locator('.procurement-panel');
      await ready(panel.getByRole('heading', { name: '软件采购', exact: true }));
      await panel.getByRole('button').filter({ hasText: cmd.purpose }).first().click();
      const detail = panel.locator('article').filter({ has: page.getByRole('heading', { name: `申请 ${cmd.request}`, exact: true }) });
      await ready(detail);
      if (cmd.op === 'approve') {
        await detail.getByLabel('审批理由', { exact: true }).fill('核对整单的用途、价格和接收人');
        await detail.getByRole('button', { name: '批准当前关口', exact: true }).click();
      } else {
        // This page keeps polling the supplier after delivery. Wait for the employee-visible
        // result on this request rather than treating global network idle as the receipt.
        await ready(detail.getByText(/交付已完成|交付成功/).first());
      }
      break;
    }
    default: throw new Error('unknown operation');
  }
}

async function control(config) {
  ({ origin, entry } = JSON.parse(config));
  if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw new Error('loopback required');
  // Projection helpers are also imported by tests without the browser dependencies.
  const { chromium } = require('@playwright/test');
  browser = await chromium.launch({ headless: true, channel: process.platform === 'win32' ? 'msedge' : undefined,
    env: process.env, args: ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'] });
  try {
  for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
    const cmd = JSON.parse(line);
    // Keep still-active requests through lifecycle boundaries so close/cancel outcomes
    // can be returned on the control channel instead of being lost at stdin EOF.
    calls = ['switch-role', 'reload', 'teardown'].includes(cmd.op)
      ? [...pending].map(req => byRequest.get(req)).filter(Boolean) : [];
    tasks = [];
    if (cmd.op === 'open') previousKey = null;
    activeDevProjection = devSendProjection(cmd);
    const nSend = activeDevProjection ? {} : null;
    const legacySend = cmd.op === 'send' && Number.isInteger(cmd.round) && cmd.round >= 1 &&
      cmd.round <= (Object.hasOwn(extendedRounds, cmd.case_id) ? extendedRounds[cmd.case_id] : 0);
    extended = legacySend || nSend ? { responses: [], dom: null } : null;
    let ok = true, snapshot = null;
    try { await action(cmd, nSend); } catch { ok = false; }
    if (page) {
      try {
        if (cmd.op === 'observe') await Promise.all(tasks);
        else await settle();
        snapshot = await state();
        if (cmd.op === 'send' || cmd.op === 'choose') {
          const created = calls.filter(call => call.method === 'POST' && call.path === CONVERSATIONS && call.status === 200);
          if (created.length) {
            const settled = created.length === 1 && await checkCreatedThread(created[0]);
            snapshot = await state();
            const createdSid = createdSids.get(created[0]) ?? null;
            snapshot.thread_handoff = { sid: createdSid,
              settled: settled && snapshot.sid === createdSid && !snapshot.entry };
            if (!snapshot.thread_handoff.settled) ok = false;
          }
        }
        // A failed/no-op send must not attribute the last historical reply to
        // this round, even when the same text was sent twice in a row.
        if (legacySend || (nSend && Number.isInteger(nSend.userTurns) &&
            (snapshot.entry !== nSend.start || snapshot.user_turns > nSend.userTurns))) {
          extended.dom = await extendedDom(page, cmd.case_id, cmd.round, activeDevProjection, cmd.text);
        }
        if (cmd.op === 'send' && snapshot.entry) {
          const last = conversationLocators(page).users.last().locator(':scope > .say');
          snapshot.sent_text_visible = await last.isVisible() && (await last.innerText()).trim() === cmd.text.trim();
        }
      } catch { ok = false; }
    }
    // DOM reads can overlap a new background GET after settle() returned.
    // Snapshot the wire immediately after the bounded drain, even on timeout.
    if (page && cmd.op !== 'observe') {
      if (!await drainInFlight(pending, tasks) || pending.size) ok = false;
    }
    process.stdout.write(JSON.stringify({ ok, calls, state: snapshot,
      ...(extended ? { extended } : {}) }) + '\n');
  }
  } finally { await browser.close(); }
}

if (process.env.CASEFLOW_ACCEPTANCE_BROWSER) await control(process.env.CASEFLOW_ACCEPTANCE_BROWSER);
