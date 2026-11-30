// Read-only browser acceptance for the ten-person procurement demo.
import { randomUUID } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const area = new URL('../tmp/procurement-chat-demo/', import.meta.url);
const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
const roster = {
  employee_01: ['林澈', 'employee', 'front'],
  employee_02: ['周宁', 'employee', 'front'],
  hr_01: ['许岚', 'hr', 'front'],
  manager_01: ['陈衡', 'manager', 'front'],
  employee_03: ['方言', 'employee', 'back'],
  employee_04: ['沈禾', 'employee', 'back'],
  hr_02: ['苏晴', 'hr', 'back'],
  manager_02: ['顾远', 'manager', 'back'],
  senior_manager_01: ['何峻', 'senior_manager', 'company'],
  finance_01: ['唐静', 'finance', 'company'],
};
const groups = {
  employee: ['员工', 'employee'], hr: ['HR', 'hr'], manager: ['部门主管', 'team_lead'],
  senior_manager: ['上级主管', 'team_lead'], finance: ['共享财务', 'finance'],
};
const identityPath = '/v1/approval-requests/identity';
const peoplePath = '/v1/procurement/people';
const readPaths = new Set([
  '/approvals', '/favicon.ico', identityPath, peoplePath, '/v1/approval-requests',
  '/v1/workspace/capabilities', '/v1/assistant/conversations',
]);
const personKeys = ['id', 'display_name', 'department_id'];
const identityKeys = ['id', 'role', 'department_id'];
const stages = new Set(['page', 'login', 'identity', 'assistant', 'people', 'people_scope',
  'relogin', 'blocked_request', 'browser_context']);
const secretPattern = /bearer\s+|(?:sk-(?:proj-)?|pk_live_|gh[pousr]_|github_pat_|xox[baprs]-|akia|asia|eyJhbGci|gAAAAAB)[\w-]{8,}|:\/\/[^\s/]+:[^\s/]+@/i;

function check(condition) {
  if (!condition) throw new Error('company login check failed');
}

function exactKeys(value, keys) {
  return value && typeof value === 'object' && !Array.isArray(value) &&
    Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

export function parseSheet(text) {
  const links = [...text.matchAll(/^\[进入采购助手\]\(http:\/\/127\.0\.0\.1:([1-9]\d{0,4})\/approvals#\/assistant\)[ \t]*\r?$/gm)];
  check(links.length === 1 && Number(links[0][1]) <= 65535);
  const entry = new URL(`http://127.0.0.1:${links[0][1]}/approvals#/assistant`);
  const codes = new Map();
  for (const line of text.split(/\r?\n/)) {
    if (!line.trimStart().startsWith('|')) continue;
    const cells = line.trim().split('|').map(cell => cell.trim());
    if (cells[1] === '姓名' || cells.slice(1, -1).every(cell => /^:?-{3,}:?$/.test(cell))) continue;
    check(cells.length === 7 && cells[0] === '' && cells[6] === '');
    const [, name, quotedId, roleLabel, dept, quotedCode] = cells;
    const id = /^`([a-z_]+_\d{2})`$/.exec(quotedId)?.[1];
    const code = /^`([A-Za-z0-9_-]{32})`$/.exec(quotedCode)?.[1];
    check(Object.hasOwn(roster, id) && code && !codes.has(id));
    const [expectedName, group, department] = roster[id];
    check(name === expectedName && dept === department && roleLabel === groups[group][0]);
    codes.set(id, code);
  }
  check(codes.size === Object.keys(roster).length && new Set(codes.values()).size === codes.size);
  return { entry, codes };
}

function expectedIdentity(id) {
  const [, group, department_id] = roster[id];
  return { id, role: groups[group][1], department_id };
}

function expectedPeople(id) {
  const [, group, department] = roster[id];
  return Object.keys(roster).filter(person => person === id || group === 'senior_manager' ||
    (['hr', 'manager'].includes(group) && roster[person][2] === department)).sort();
}

export function verifyIdentity(id, body) {
  const expected = expectedIdentity(id);
  check(body?.active === true && identityKeys.every(key => body[key] === expected[key]) &&
    Array.isArray(body.roles) && body.roles.every(role => role === expected.role));
  return { id: body.id, role: body.role, department_id: body.department_id };
}

export function verifyPeople(id, body) {
  check(exactKeys(body, ['department_id', 'items']) && body.department_id === roster[id][2] &&
    Array.isArray(body.items));
  const expected = expectedPeople(id);
  const byId = new Map();
  for (const person of body.items) {
    check(exactKeys(person, personKeys) && expected.includes(person.id) && !byId.has(person.id) &&
      person.department_id === roster[person.id][2] && person.display_name === roster[person.id][0]);
    byId.set(person.id, person);
  }
  check(byId.size === expected.length);
  return expected.map(person => byId.get(person));
}

async function login(page, entry, code) {
  await page.locator('#credential').fill(code);
  const [response] = await Promise.all([
    page.waitForResponse(res => res.url() === `${entry.origin}${identityPath}` &&
      res.request().method() === 'GET'),
    page.getByRole('button', { name: '进入工作台', exact: true }).click(),
  ]);
  return response;
}

async function waitForAssistant(page, entry) {
  await page.getByRole('textbox', { name: /^(直接说要办的事|采购咨询或办理)$/ })
    .waitFor({ state: 'visible' });
  check(page.url() === entry.href);
}

export async function verifyLogin(browser, entry, id, code) {
  const result = { id, failure: null, identity: null, people: null };
  let stage = 'browser_context';
  let blocked = false;
  let context;
  try {
    context = await browser.newContext({ serviceWorkers: 'block', acceptDownloads: false });
    await context.route('**/*', route => {
      const { origin, pathname, search } = new URL(route.request().url());
      if (origin === entry.origin && ['GET', 'HEAD'].includes(route.request().method()) &&
          !search && (readPaths.has(pathname) || pathname.startsWith('/approval-assets/'))) {
        return route.continue();
      }
      blocked = true;
      return route.abort();
    });
    await context.routeWebSocket('**/*', ws => {
      blocked = true;
      return ws.close();
    });
    context.on('request', request => { if (request.redirectedFrom()) blocked = true; });
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    stage = 'page';
    const html = await page.goto(entry.href, { timeout: 12000 });
    check(html?.status() === 200 && page.url() === entry.href);

    stage = 'login';
    const response = await login(page, entry, code);
    stage = 'identity';
    check(response.status() === 200);
    result.identity = verifyIdentity(id, await response.json());

    stage = 'assistant';
    await waitForAssistant(page, entry);

    stage = 'people';
    const directory = await page.evaluate(async ({ path, code }) => {
      const response = await fetch(path, {
        headers: { Authorization: `Bearer ${code}` }, redirect: 'error',
        signal: AbortSignal.timeout(8000),
      });
      return response.status === 200 ? response.json() : null;
    }, { path: peoplePath, code });
    stage = 'people_scope';
    result.people = verifyPeople(id, directory);

    stage = 'relogin';
    await page.reload();
    const reopened = await login(page, entry, code);
    check(reopened.status() === 200);
    verifyIdentity(id, await reopened.json());
    await waitForAssistant(page, entry);
  } catch {
    // Playwright errors can include the login input; only emit fixed stage names.
    result.failure = stage;
  } finally {
    await context?.close();
  }
  if (blocked) result.failure = 'blocked_request';
  return result;
}

export function encodeEvidence(report, codes) {
  check(exactKeys(report, ['ok', 'checks']) && typeof report.ok === 'boolean' &&
    Array.isArray(report.checks) && report.checks.length === codes.size);
  const seen = new Set();
  for (const row of report.checks) {
    check(exactKeys(row, ['id', 'failure', 'identity', 'people']) &&
      codes.has(row.id) && !seen.has(row.id) && (row.failure === null || stages.has(row.failure)));
    seen.add(row.id);
    if (row.identity !== null) {
      const expected = expectedIdentity(row.id);
      check(exactKeys(row.identity, identityKeys) && identityKeys.every(key => row.identity[key] === expected[key]));
    }
    if (row.people !== null) {
      verifyPeople(row.id, { department_id: roster[row.id][2], items: row.people });
    }
    check(row.failure !== null || (row.identity !== null && row.people !== null));
  }
  check(report.ok === report.checks.every(row => row.failure === null));
  const text = JSON.stringify(report, null, 2) + '\n';
  check(!secretPattern.test(text) && [...codes.values()].every(code => !text.includes(code)));
  return text;
}

export async function launchBrowser() {
  const osKeys = ['SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'PATH', 'TEMP', 'TMP', 'TMPDIR', 'HOME',
    'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'LANG', 'LC_ALL'];
  // Do not let Playwright debugging print actions that include the access code.
  for (const key of ['DEBUG', 'DEBUG_FILE', 'PWDEBUG', 'PWDEBUGIMPL', 'NODE_DEBUG']) delete process.env[key];
  const { chromium } = require('@playwright/test');
  return chromium.launch({
    headless: true, channel: process.platform === 'win32' ? 'msedge' : undefined,
    env: Object.fromEntries(Object.entries(process.env).filter(([key]) => osKeys.includes(key.toUpperCase()))),
    args: ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'],
  });
}

async function main() {
  let step = 'login sheet';
  try {
    const { entry, codes } = parseSheet(await readFile(new URL('company-logins.md', area), 'utf8'));
    step = 'browser launch';
    const browser = await launchBrowser();
    step = 'browser checks';
    const checks = [];
    try {
      for (const [id, code] of codes) checks.push(await verifyLogin(browser, entry, id, code));
    } finally {
      await browser.close();
    }
    step = 'evidence';
    const passed = checks.filter(row => row.failure === null).length;
    const report = encodeEvidence({ ok: passed === codes.size, checks }, codes);
    const output = new URL(`company-login-check-${randomUUID()}.json`, area);
    await writeFile(output, report, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    console.log(`${passed}/${codes.size} company logins passed. Evidence: ${fileURLToPath(output)}`);
    if (passed !== codes.size) process.exitCode = 1;
  } catch {
    console.error(`Company login check failed: ${step}.`);
    process.exitCode = 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
