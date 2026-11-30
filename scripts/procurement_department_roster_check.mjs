// Real page interactions; the private access code is accepted only on stdin.
import { createHash } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { readConversation } from './procurement_conversation_acceptance_browser.mjs';

const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
const { chromium, expect } = require('@playwright/test');
const purchase = '给本部门的两位员工办理 `design-seat` 两席，用途“设计联调”';
const quote = '请为当前草稿取得正式报价，先别提交。';
const steps = ['login', 'fresh', 'purchaseSent', 'draftBeforeReload',
  'reloadSameThread', 'draftAfterReload', 'noQuoteBeforeAsked', 'quoteSent', 'quoteAmount', 'quoteOnPage', 'noSubmit'];
const keys = ['requestsBefore', 'requestsAfter', 'submissions', 'submitAttempts',
  'quotePosts', 'earlyQuotes', 'quoteObservations', 'conflicts', 'quantity', 'unitCents', 'totalCents', 'turnsBeforeQuote'];
const draftKeys = ['oneLine', 'sku', 'twoSeats', 'exactRecipients', 'purpose'];
const envKeys = new Set(['SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'COMSPEC', 'USERPROFILE', 'LOCALAPPDATA',
  'APPDATA', 'SYSTEMDRIVE', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'HOME', 'LANG', 'LC_ALL', 'TMP', 'TEMP', 'TMPDIR']);
const secret = /\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b/;
const exact = (object, fields) => object && Object.keys(object).sort().join('|') === [...fields].sort().join('|');
const check = ok => { if (!ok) throw new Error('Check failed'); };
const sha256 = value => createHash('sha256').update(value).digest('hex');
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const runPath = /^\/v1\/assistant\/conversations\/[a-f0-9-]+\/runs(?:\/[^/]+)?$/;
const writePath = /^(?:\/v1\/procurement\/requests(?:\/|$)|\/v1\/approval-requests(?:\/|$)|\/v1\/assistant\/conversations\/[^/]+\/(?:confirmations|submissions)(?:\/|$))/;

async function run({ origin, code }, evidence) {
  let browser, page, sid, quoteRecord;
  const pending = new Set(), tasks = [];
  let traffic = 0, phase = '';
  const stats = evidence.stats;
  const button = name => page.getByRole('button', { name, exact: typeof name === 'string' });
  const entry = () => page.getByRole('textbox', { name: /直接说要办的事|采购咨询或办理/ });
  const thread = () => page.getByRole('textbox', { name: '描述需求', exact: true });
  const pane = () => page.getByRole('region', { name: '采购方案编辑', exact: true });
  const hash = () => new URL(page.url()).hash;
  const threadId = () => /^#\/assistant\/([a-f0-9-]{36})$/.exec(hash())?.[1];
  async function step(name, action) {
    phase = name;
    try { await action(); evidence.checks[name] = true; return true; }
    catch { evidence.checks[name] = false; return false; }
  }
  async function read(path) {
    const response = await page.request.get(origin + path, {
      headers: { Authorization: 'Bearer ' + code }, maxRedirects: 0, timeout: 10000,
    });
    check(response.ok());
    return response.json();
  }
  async function login() {
    const credential = page.locator('#credential');
    await expect(credential.or(page.locator('.account strong'))).toBeVisible();
    if (await credential.isVisible()) {
      await credential.fill(code);
      await button('进入工作台').click();
    }
    await expect(page.locator('.account strong')).toHaveText('manager_01');
  }
  async function settle() {
    await expect.poll(async () => {
      const previous = traffic;
      await wait(450);
      return pending.size === 0 && previous === traffic;
    }, { timeout: 35000 }).toBe(true);
    await Promise.all(tasks.splice(0));
  }
  async function send(text) {
    const inThread = await thread().isVisible();
    await (inThread ? thread() : entry()).fill(text);
    await button(inThread ? '发送并查证' : '发送').click();
    await settle();
    if (inThread) {
      await expect(page.locator('article.turn.me').last()).toContainText(text);
      check(threadId() === sid);
    }
  }
  async function checkDraft(result) {
    if (!await pane().isVisible()) {
      await button(/^(编辑草稿|修改草稿|改用表单填写|填写采购草稿|打开草稿)$/).filter({ visible: true }).first().click();
    }
    try {
      const rows = pane().locator('fieldset');
      await pane().getByLabel('采购用途', { exact: true }).waitFor();
      const observed = await pane().evaluate(node => {
        const row = node.querySelector('fieldset');
        return {
          lines: node.querySelectorAll('fieldset').length,
          sku: row?.querySelector('select:not([multiple])')?.value,
          seats: row?.querySelector('input[type=number]')?.value,
          people: [...(row?.querySelector('select[multiple]')?.selectedOptions ?? [])].map(x => x.value).sort(),
          purpose: node.querySelector('input:not([type])')?.value,
        };
      });
      Object.assign(result, { oneLine: observed.lines === 1, sku: observed.sku === 'design-seat',
        twoSeats: observed.seats === '2', exactRecipients: observed.people.join(',') === 'employee_01,employee_02',
        purpose: observed.purpose === '设计联调' });
      check(Object.values(result).every(Boolean));
    } finally {
      await page.getByRole('region', { name: '草稿区', exact: true }).getByRole('button', { name: '收起', exact: true }).click();
    }
  }
  try {
    if (!await step('login', async () => {
      browser = await chromium.launch({ headless: true, channel: process.platform === 'win32' ? 'msedge' : undefined,
        env: Object.fromEntries(Object.entries(process.env).filter(([key]) => envKeys.has(key.toUpperCase()))),
        args: ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'] });
      const context = await browser.newContext({ viewport: { width: 1440, height: 980 }, serviceWorkers: 'block' });
      page = await context.newPage();
      page.setDefaultTimeout(7000);
      page.on('request', req => {
        const url = new URL(req.url());
        if (url.origin !== origin || !url.pathname.startsWith('/v1/')) return;
        traffic++;
        pending.add(req);
        if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method()) && writePath.test(url.pathname)) stats.submitAttempts++;
        if (req.method() === 'POST' && /\/quote$/.test(url.pathname)) stats.quotePosts++;
      });
      for (const event of ['requestfinished', 'requestfailed']) page.on(event, req => pending.delete(req));
      page.on('response', res => {
        const url = new URL(res.url());
        if (url.origin !== origin || !url.pathname.startsWith('/v1/')) return;
        if (res.status() === 409) stats.conflicts++;
        if (!runPath.test(url.pathname) || !res.ok()) return;
        const requested = phase === 'quoteSent';
        tasks.push(res.json().then(body => {
          for (const observation of body.result?.observations ?? []) {
            if (observation.tool !== 'quote' || observation.effect !== 'auxiliary_quote_write') continue;
            if (!requested) { stats.earlyQuotes++; continue; }
            const item = observation.items?.[0]?.data;
            if (item?.item_id === 'design-seat') {
              quoteRecord = item;
              stats.quoteObservations++;
            }
          }
        }).catch(() => {}));
      });
      const html = await page.goto(origin + '/approvals#/assistant');
      check(html?.status() === 200 && new URL(page.url()).origin === origin);
      const asset = await page.locator('script[src^="/approval-assets/"]').first().getAttribute('src');
      check(/^\/approval-assets\/(?:assets\/)?[A-Za-z0-9_.-]+\.js$/.test(asset));
      const js = await page.request.get(origin + asset, { maxRedirects: 0 });
      check(js.ok());
      evidence.bundleSha256 = sha256(await js.body());
      await login();
      await expect(entry()).toBeVisible();
    })) return;
    if (!await step('fresh', async () => {
      stats.requestsBefore = (await read('/v1/procurement/requests')).items.length;
      check(stats.requestsBefore === 0 && (await read('/v1/assistant/conversations')).items.length === 0);
    })) return;
    try {
      if (!await step('purchaseSent', async () => {
        await send(purchase);
        sid = threadId();
        check(sid);
        await expect(page.locator('article.turn.me')).toHaveCount(1);
        await expect(page.locator('article.turn.me').last()).toContainText(purchase);
      })) return;
      await step('draftBeforeReload', () => checkDraft(evidence.beforeReload));
      if (await step('reloadSameThread', async () => {
        check((await page.reload())?.status() === 200);
        await login();
        await expect(thread()).toBeVisible();
        check(threadId() === sid);
      })) await step('draftAfterReload', () => checkDraft(evidence.afterReload));
      await step('noQuoteBeforeAsked', async () => {
        stats.turnsBeforeQuote = await page.locator('article.turn.me').count();
        check(stats.turnsBeforeQuote === 1 && stats.earlyQuotes === 0 && stats.quotePosts === 0);
      });
      if (await step('quoteSent', () => send(quote))) {
        await step('quoteAmount', async () => {
          for (const [key, value] of Object.entries({ quantity: quoteRecord?.quantity, unitCents: quoteRecord?.unit_price_cents,
            totalCents: quoteRecord?.total_cents })) if (Number.isSafeInteger(value)) stats[key] = value;
          check(stats.quantity === 2 && stats.unitCents === 259900 && stats.totalCents === 519800 && quoteRecord?.currency === 'CNY');
        });
        await step('quoteOnPage', async () => {
          const { chat_messages, guidance } = await readConversation(page);
          const reply = [...chat_messages, ...guidance].join(' ');
          check(/供应商正式报价|正式报价[：:]/.test(reply) && /5,?198(?:\.00)?/.test(reply) && /未提交/.test(reply));
        });
      }
    } finally {
      await step('noSubmit', async () => {
        await settle();
        stats.requestsAfter = (await read('/v1/procurement/requests')).items.length;
        stats.submissions = sid ? (await read('/v1/assistant/conversations/' + sid)).submissions.length : null;
        check(stats.submitAttempts === 0 && stats.requestsAfter === 0 && (sid ? stats.submissions === 0 : true));
      });
    }
  } finally {
    await browser?.close();
  }
}

async function main() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  check(exact(input, ['origin', 'code']) && /^http:\/\/127\.0\.0\.1:[1-9][0-9]{0,4}$/.test(input.origin) &&
    new URL(input.origin).port && /^[A-Za-z0-9_-]{32}$/.test(input.code));
  const evidence = {
    bundleSha256: null, caseSha256: sha256(JSON.stringify([purchase, quote])),
    checks: Object.fromEntries(steps.map(name => [name, null])),
    stats: Object.fromEntries(keys.map(name => [name, /^(?:requests|submissions|quantity|unitCents|totalCents|turns)/.test(name) ? null : 0])),
    beforeReload: Object.fromEntries(draftKeys.map(name => [name, null])),
    afterReload: Object.fromEntries(draftKeys.map(name => [name, null])),
  };
  await run(input, evidence);
  check(exact(evidence, ['bundleSha256', 'caseSha256', 'checks', 'stats', 'beforeReload', 'afterReload']) &&
    exact(evidence.checks, steps) && exact(evidence.stats, keys) &&
    [evidence.beforeReload, evidence.afterReload].every(draft => exact(draft, draftKeys)) &&
    [evidence.checks, evidence.beforeReload, evidence.afterReload].every(object =>
      Object.values(object).every(x => x === null || typeof x === 'boolean')) &&
    Object.values(evidence.stats).every(x => x === null || (Number.isSafeInteger(x) && x >= 0)) &&
    [evidence.bundleSha256, evidence.caseSha256].every(x => x === null || /^[a-f0-9]{64}$/.test(x)));
  const text = JSON.stringify(evidence, null, 2) + '\n';
  check(!text.includes(input.code) && !secret.test(text));
  await writeFile(process.argv[2], text, { flag: 'wx', mode: 0o600 });
  process.exitCode = Object.values(evidence.checks).every(x => x === true) ? 0 : 1;
}

main().catch(() => { process.exitCode = 2; });
