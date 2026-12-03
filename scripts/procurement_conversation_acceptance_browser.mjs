// JSON-line control channel. All business actions are performed on the real page.
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { createInterface } from 'node:readline';

const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
const { chromium } = require('@playwright/test');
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

export function recordRequestFailure(call, error) {
  call.error = error;
  call.aborted = call.path === CAPABILITIES && error === 'net::ERR_ABORTED';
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

async function login(actor, fragment) {
  if (context) await context.close();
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
    if (call) recordRequestFailure(call, req.failure()?.errorText ?? null);
  });
  page.on('requestfinished', req => pending.delete(req));
  page.on('response', res => {
    const call = byRequest.get(res.request());
    if (!call) return;
    call.status = res.status();
    if (call.method === 'GET' || !/^\/v1\/assistant\//.test(call.path)) return;
    tasks.push(res.json().then(body => {
      call.result = projectAssistantResult(call.path, body);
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
  return { sid: uuid(route.match(/^#\/assistant\/([^/]+)$/)?.[1]),
    request: uuid((await linked.first().getAttribute('href', { timeout: 250 }).catch(() => ''))?.split('/').at(-1)),
    fields, purpose: await input.isVisible() ? await input.inputValue() : null, text,
    ...conversation, assistant_text: [conversation.assistant_text, ...decision].join('\n'),
    proposal: await proposal().isVisible(), can_submit: await confirmation().isVisible() && await confirmation().isEnabled(),
    entry: await entryInput().isVisible(), bundle, errors, external };
}

async function action(cmd) {
  switch (cmd.op) {
    case 'open': await login(cmd.actor, '/assistant'); await ready(entryInput()); break;
    case 'send': {
      const start = await entryInput().isVisible();
      const box = start ? entryInput() : threadInput();
      await box.fill(cmd.text);
      await button(start ? '发送' : '发送并查证').click();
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
      const html = await page.reload();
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
  browser = await chromium.launch({ headless: true, channel: process.platform === 'win32' ? 'msedge' : undefined,
    env: process.env, args: ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'] });
  try {
  for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
    const cmd = JSON.parse(line);
    calls = []; tasks = [];
    let ok = true, snapshot = null;
    try { await action(cmd); } catch { ok = false; }
    if (page) {
      try {
        if (cmd.op === 'observe') await Promise.all(tasks);
        else await settle();
        snapshot = await state();
        if (cmd.op === 'send' && snapshot.entry) {
          const last = conversationLocators(page).users.last().locator(':scope > .say');
          snapshot.sent_text_visible = await last.isVisible() && (await last.innerText()).trim() === cmd.text.trim();
        }
      } catch { ok = false; }
    }
    process.stdout.write(JSON.stringify({ ok, calls, state: snapshot }) + '\n');
  }
  } finally { await browser.close(); }
}

if (process.env.CASEFLOW_ACCEPTANCE_BROWSER) await control(process.env.CASEFLOW_ACCEPTANCE_BROWSER);
