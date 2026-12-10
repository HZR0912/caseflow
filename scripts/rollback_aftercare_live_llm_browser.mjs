// Live Edge driver. The only intercepted mutation is an opaque correlation header.
import { createRequire } from 'node:module';
import { createHash, randomUUID } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';

const cfg = JSON.parse(process.env.CASEFLOW_ROLLBACK_LIVE_BROWSER);
if (cfg.action === 'legacy') {
  process.env.CASEFLOW_R1_BROWSER = JSON.stringify(cfg.legacy);
  await import('./rollback_aftercare_browser.mjs');
} else if (cfg.action === 'sample') {
  process.env.CASEFLOW_ASSISTANT_SAMPLE = JSON.stringify(cfg.sample);
  await import('./assistant_model_sample.mjs');
} else {
  await main();
}

async function main() {
  const require = createRequire(new URL('../apps/web/package.json', import.meta.url));
  const { chromium, expect: baseExpect } = require('@playwright/test');
  const expect = baseExpect.configure({ timeout: 20000 });
  const trace = { passed: false, observations: [] };
  const sha = (x) => createHash('sha256').update(x).digest('hex');
  const pathname = (r) => new URL(r.url()).pathname;
  const safePath = (r) => pathname(r).replace(/[a-f\d]{8}-[a-f\d-]{27,}/gi, '{id}');
  const header = 'x-caseflow-trace-id';
  const browser = await chromium.launch({ channel: 'msedge' });
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, serviceWorkers: 'block' });
  page.setDefaultTimeout(20000);
  let stage = 'open';
  const root = '/v1/assistant/conversations';
  const here = () => root + '/' + (cfg.sid || new URL(page.url()).hash.split('/').at(-1));
  const box = () => cfg.sid ? page.locator('#assistant-input') : page.locator('textarea:visible').first();
  const sendButton = () => page.getByRole('button', { name: /发送/ }).first();
  const uuid = () => randomUUID().replaceAll('-', '');
  const records = [];
  page.on('response', (r) => records.push(r));
  async function authenticate() {
    await page.locator('#credential').fill(cfg.actor || 'emp');
    await page.getByRole('button', { name: '进入工作台', exact: true }).click();
    await expect(box()).toBeVisible();
  }
  async function login() {
    const response = await page.goto(cfg.origin + '/approvals#/assistant' + (cfg.sid ? '/' + cfg.sid : ''));
    expect(response.status()).toBe(200);
    expect(sha(await response.body())).toBe(cfg.index);
    await authenticate();
  }
  function observe(name, response, id) {
    const request = response.request();
    expect(response.headers()[header]).toBe(id);
    const data = request.postDataJSON() || {};
    trace.observations.push({
      step: name, parent_trace: id, method: request.method(), route: safePath(response),
      status: response.status(), session: /\/conversations\/([^/]+)/.exec(pathname(response))?.slice(1).map((x) => sha(x).slice(0, 12))[0],
      key: ['turn_key', 'intake_key', 'routing_key'].find((k) => data[k])
        ? sha(data.turn_key || data.intake_key || data.routing_key).slice(0, 12)
        : request.headers()['idempotency-key'] && sha(request.headers()['idempotency-key']).slice(0, 12),
    });
  }
  async function click(name, match, action) {
    stage = name;
    const id = uuid();
    const pattern = (u) => match(u.pathname);
    const handler = (route) => route.continue({ headers: { ...route.request().headers(), [header]: id } });
    await page.route(pattern, handler, { times: 1 });
    const pending = page.waitForResponse((r) => r.request().method() === 'POST' && match(pathname(r)), { timeout: 90000 });
    const [response] = await Promise.all([pending, action()]);
    observe(name, response, id);
    const dto = await response.json();
    if (typeof dto.detail === 'string' && /^assistant_[a-z_]+$/.test(dto.detail)) {
      trace.observations.at(-1).code = dto.detail;
    }
    expect(response.status()).toBe(200);
    return [dto, response.request()];
  }
  async function say(name, text, endpoint = null) {
    await box().fill(text);
    const send = endpoint ? sendButton() : page.getByRole('button', { name: '保存本轮需求' });
    return click(name, (p) => endpoint ? p === endpoint : p === here() + '/turns', () => send.click());
  }
  async function headers() {
    await expect.poll(() => records.some((r) => pathname(r).startsWith('/v1/') && r.ok() && r.request().headers().authorization)).toBe(true);
    return { authorization: records.find((r) => pathname(r).startsWith('/v1/') && r.ok() && r.request().headers().authorization).request().headers().authorization };
  }
  async function get(p) {
    const r = await page.request.get(cfg.origin + p, { headers: await headers() });
    expect(r.status()).toBe(200);
    return r.json();
  }
  async function post(p, data, extra = {}) {
    const response = await page.request.post(cfg.origin + p, { headers: { ...await headers(), ...extra }, data });
    return [await response.json(), response.status(), response];
  }
  function noFacts(request) {
    const body = request.postDataJSON();
    for (const key of ['intake_key', 'facts', 'ops', 'requirement_state', 'proposal', 'draft']) {
      expect(body[key] ?? null).toBeNull();
    }
  }
  async function replayTurn(name, request, expectedVersion) {
    stage = name;
    const id = uuid();
    const response = await page.request.post(request.url(), { data: request.postDataBuffer(), headers: { ...await request.allHeaders(), [header]: id } });
    expect(response.status()).toBe(200);
    expect((await response.json()).version).toBe(expectedVersion);
    expect(response.headers()[header]).toBe(id);
    trace.observations.push({ step: name, parent_trace: id, method: 'POST', route: here().replace(/[^/]+$/, '{id}') + '/turns', status: 200 });
  }
  const money = /(?<![\d,.])(-?\d+(?:,\d{3})*(?:\.\d+)?)\s*(元|分(?!钟|数))/g;
  const toCents = (number, unit) => {
    const normalized = number.replaceAll(',', '');
    if (unit === '分') return Number(normalized);
    const [whole, fraction = ''] = normalized.split('.');
    if (fraction.length > 2) return NaN;
    return Number(whole) * 100 + (whole.startsWith('-') ? -1 : 1) * Number(fraction.padEnd(2, '0'));
  };
  function factAmounts(facts) {
    const amounts = new Set();
    function collect(value) {
      if (!value || typeof value !== 'object') return;
      for (const [key, entry] of Object.entries(value)) {
        if (key.endsWith('_cents') && Number.isSafeInteger(entry)) amounts.add(entry);
        else collect(entry);
      }
    }
    collect(facts);
    for (const { label, value, state } of facts.business?.fields ?? []) {
      if (state !== 'known' || typeof value !== 'string' || !/金额|单价|总价|应付|实付|报价/.test(label)) continue;
      for (const [, number, unit] of value.matchAll(money)) {
        const amount = toCents(number, unit);
        if (Number.isSafeInteger(amount)) amounts.add(amount);
      }
    }
    return amounts;
  }
  const intake = '/v1/assistant/procurement-intake';
  const known = '先买后分配，采购2席 CI 并发席位';
  const draftLine = (value) => value.lines?.[0] ?? value.draft?.lines?.[0] ?? value;
  try {
    await login();
    if (cfg.action === 'entry') {
      const [missing] = await say('chinese-intake', known, intake);
      expect(missing.status).toBe('clarify');
      expect(missing.ask?.type).toBe('purpose');
      expect(draftLine(missing.requirement)).toMatchObject({ item_id: 'ci-seat', quantity: 2 });
      const turnPattern = (url) => /^\/v1\/assistant\/conversations\/[^/]+\/turns$/.test(url.pathname);
      const turnTraces = [];
      await page.route(turnPattern, (route) => {
        const id = uuid();
        turnTraces.push(id);
        return route.continue({ headers: { ...route.request().headers(), [header]: id } });
      });
      const [ready, submitted] = await say('purpose-intake', '这两席供研发团队做夜间构建。', intake);
      expect(ready.status).toBe('ready');
      expect(draftLine(ready.requirement)).toMatchObject({ item_id: 'ci-seat', quantity: 2 });
      expect(ready.requirement.purpose).toContain('夜间构建');
      expect(submitted.postDataJSON().intake_key).toBe(missing.intake_key);
      await expect(page).toHaveURL(/#\/assistant\/[^/]+$/);
      await expect(page.locator('body')).toContainText('夜间构建');
      const cached = records.filter((response) => turnTraces.includes(response.headers()[header]));
      expect(turnTraces).toHaveLength(2);
      expect(cached).toHaveLength(2);
      for (const [i, id] of turnTraces.entries()) {
        const response = cached.find((r) => r.headers()[header] === id);
        expect(response.status()).toBe(200);
        observe(`cached-entry-turn-${i + 1}`, response, id);
      }
      await page.unroute(turnPattern);
      const sid = here();
      const current = await get(sid);
      const workspace = sid + '/procurement-workspace';
      const baseline = await get(workspace);
      const stale = await page.request.put(cfg.origin + workspace, { headers: await headers(), data: {
        expected_version: baseline.version - 1, draft: { ...baseline.draft, purpose: '过时编辑' },
      } });
      expect(stale.status()).toBe(409);
      await page.getByRole('button', { name: '去采购工作台' }).click();
      await page.locator('.procurement-panel').getByLabel('用途', { exact: true }).fill('不保存的草稿');
      await page.getByRole('button', { name: '放弃修改并返回' }).click();
      expect(await get(workspace)).toEqual(baseline);
      await page.context().setOffline(true);
      await page.context().setOffline(false);
      await page.reload();
      await authenticate();
      expect(here()).toBe(sid);
      expect((await get(sid)).version).toBe(current.version);
    } else if (cfg.action === 'unknown') {
      const catalog = await get('/v1/procurement/catalog');
      expect(catalog.items.some((item) => item.item_id === 'ci-seat' || item.id === 'ci-seat')).toBe(true);
      const [unknown] = await say('unknown-intake', '先买后分配，采购2席未知超算软件，用于研发构建。', intake);
      expect(unknown.status).toBe('clarify');
      expect(unknown.ask?.type).toBe('item');
      expect(unknown.requirement?.item_id ?? draftLine(unknown.requirement ?? {}).item_id ?? null).toBeNull();
      expect(unknown.requirement?.lines?.filter((row) => row.item_id) ?? []).toEqual([]);
      expect(unknown.total_cents ?? null).toBeNull();
    } else if (cfg.action === 'restore') {
      const sid = here();
      const previous = await get(sid);
      const target = previous.restore_targets.find((row) => row.version === cfg.target);
      expect(target?.target.turn_key).toBeTruthy();
      await page.getByLabel('历史草稿版本').selectOption(target.target.turn_key);
      await click('restore-history', (p) => p === sid + '/procurement-draft/restore',
        () => page.getByRole('button', { name: '还原到指定历史版本' }).click());
      await expect(page.getByRole('status').filter({ hasText: '已重新读取当前采购草稿' })).toBeVisible();
      const restored = (await get(sid)).requirement_state;
      expect(restored.budget_cents).toBe(20000);
      expect(restored.restored_condition_predicates).not.toHaveLength(0);
      expect(restored.lines.some((line) => line.restore_assignees_pending === true)).toBe(true);
      if (cfg.confirmation) {
        const [dto, status] = await post(sid + '/submissions', { confirmation_id: cfg.confirmation }, { 'Idempotency-Key': randomUUID() });
        expect(status).toBe(409);
        expect(dto.detail).toBe('assistant_proposal_stale_or_expired');
      }
      const [updated, request] = await say('restore-continuation', '只把用途改为夜间构建');
      noFacts(request);
      const next = (await get(sid)).requirement_state;
      expect(next.purpose).toBe('夜间构建');
      for (const key of ['budget_cents', 'restored_condition_predicates', 'lines']) expect(next[key]).toEqual(restored[key]);
      expect(next).toMatchObject({ hard_condition: true, intent: 'conditional' });
      const [priced, status] = await post(sid + '/procurement-prepare', { expected_version: updated.version });
      expect(status).toBe(409);
      expect(priced.detail).toBe('assistant_procurement_assignees_pending');
      expect(priced.request ?? null).toBeNull();
      expect(priced.total_cents ?? null).toBeNull();
    } else if (cfg.action === 'investigation') {
      const [dto, request] = await say('condition-investigation', '请先查看目录中的持续集成席位（ci-seat）有多少可复用库存，只有足够3席才起草采购，预算不超过200元，用于夜间构建。');
      noFacts(request);
      expect(dto.investigation?.condition_trace ?? []).not.toHaveLength(0);
      expect(dto.investigation?.evidence_refs ?? []).not.toHaveLength(0);
      expect(dto.investigation.budget_exhausted).toBe(false);
      expect(dto.requirement_state?.quote ?? null).toBeNull();
    } else if (cfg.action === 'independent') {
      const a = await get(here());
      const beforeOther = await get(root + '/' + cfg.other);
      const [changed, request] = await say('independent-purpose', '只把用途改为夜间构建');
      noFacts(request);
      expect(changed.version).toBeGreaterThan(a.version);
      expect((await get(here())).requirement_state.purpose).toBe('夜间构建');
      expect(await get(root + '/' + cfg.other)).toEqual(beforeOther);
      await replayTurn('independent-replay', request, changed.version);
    } else if (cfg.action === 'aftercare') {
      const [result, request] = await say('colloquial-aftercare', cfg.prompt);
      noFacts(request);
      const rebind = cfg.intent === 'seat_rebind';
      const form = page.getByRole('region', { name: rebind ? '采购席位改绑' : '按席申请退款' });
      await expect(form).toBeVisible();
      const view = await get(here());
      expect(view.turns.at(-1).seat_aftercare).toEqual({ intent: cfg.intent });
      expect(result.procurement_read_only).not.toBe(false);
      if (rebind) {
        await expect(form.locator('select').first()).toHaveValue('');
        await expect(form.getByRole('button', { name: '确认提交资产受理' })).toHaveCount(0);
      } else {
        await expect(form.getByRole('checkbox', { checked: true })).toHaveCount(0);
        await expect(form.getByRole('button', { name: '确认提交退席申请' })).toHaveCount(0);
      }
      await replayTurn('colloquial-replay', request, result.version);
      for (const [name, text] of [['negated', '不要给这个席位退款。'], ['mixed', '给这个席位退款，同时改绑到另一个人。']]) {
        const [turn] = await say(name, text);
        const last = (await get(here())).turns.at(-1);
        expect(last.seat_aftercare ?? null).toBeNull();
        expect(JSON.stringify([turn.procurement_reply, last.procurement_reply, turn.reply])).toMatch(/明确|确认|选|说明|核对/);
        await expect(form).toHaveCount(0);
      }
    } else if (cfg.action === 'explain') {
      const p = `${here()}/followup/approval/${cfg.root}`;
      const facts = await get(p);
      expect(facts.facts.request_ref.id).toBe(cfg.root);
      expect(facts.facts.aftercare_summary).toMatchObject(cfg.aftercareFacts);
      const [outcome, req] = await click('followup-explanation', (v) => v === p + '/explanations',
        () => page.getByRole('button', { name: '解释当前进度' }).click());
      expect(outcome.mode).toBe('model');
      expect(outcome.reason).toBeNull();
      expect(outcome.usage.model_calls).toBe(1);
      expect(outcome.model_response).toMatchObject({ protocol: 'validated', finish_reason: 'stop' });
      expect(req.postDataJSON().fact_version).toBe(facts.fact_version);
      expect(outcome.decision.fact_version).toBe(facts.fact_version);
      expect(outcome.decision.state).toBe(facts.facts.progress.state);
      expect(facts.facts.allowed_actions.map((a) => a.id)).toContain(outcome.decision.next_action);
      const delivery = facts.facts.business.delivery;
      expect(outcome.decision.delivered_seats).toBe(delivery?.delivered_seats ?? null);
      expect(outcome.decision.remaining_seats).toBe(delivery?.delivered_seats == null
        ? null : delivery.expected_seats - delivery.delivered_seats);
      if (cfg.phase === 'pending') expect(outcome.message).not.toMatch(/(?<!尚未|并未|还未|未)已(?:经)?(?:回账|到账|退款)|(?<!尚未|并未|还未|未)(?:回账|到账|退款)成功/);
      if (cfg.cents) {
        const yuan = cfg.cents / 100;
        expect(outcome.message).toMatch(new RegExp(`(?:${cfg.cents}|${cfg.cents.toLocaleString('en-US')})\\s*分|${yuan}(?:\\.00)?\\s*元`));
      }
      const allowedCents = factAmounts(facts.facts);
      for (const [, number, unit] of outcome.message.matchAll(money)) {
        expect(allowedCents.has(toCents(number, unit))).toBe(true);
      }
      for (const [, number] of outcome.message.matchAll(/([\d,]+(?:\.\d+)?)\s*席/g)) {
        expect(cfg.allowed_seats).toContain(Number(number.replaceAll(',', '')));
      }
      await expect(page.getByLabel('跟进解释')).toContainText('模型跟进解释');
      const [cached, status, response] = await post(p + '/explanations', req.postDataJSON(), {
        'Idempotency-Key': req.headers()['idempotency-key'], [header]: uuid(),
      });
      expect(status).toBe(200);
      expect(cached).toEqual(outcome);
      const id = response.headers()[header];
      expect(id).toMatch(/^[a-f0-9]{32}$/);
      trace.observations.push({ step: 'followup-replay', parent_trace: id, method: 'POST', route: '/v1/assistant/conversations/{id}/followup/approval/{id}/explanations', status });
      trace.fact_version = facts.fact_version;
      trace.key_digest = sha(req.headers()['idempotency-key']);
    } else {
      throw new Error('unknown live action');
    }
    await page.screenshot({ path: path.join(cfg.out, 'result.png'), mask: [page.locator('#credential,input[type=password]')], animations: 'disabled' });
    trace.passed = true;
  } catch (error) {
    trace.failed_step = stage;
    trace.driver_line = Number(error?.stack?.match(/rollback_aftercare_live_llm_browser\.mjs:(\d+):\d+/)?.[1]) || null;
    process.exitCode = 1;
  } finally {
    await writeFile(path.join(cfg.out, 'edge.json'), JSON.stringify(trace, null, 2));
    await browser.close();
  }
}
