import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import FollowupPanel from '../src/FollowupPanel.vue';
import { token } from '../src/session';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const storageKey = 'caseflow.assistant.thinking_mode';
const root = '/v1/assistant/conversations';
const intakePath = '/v1/assistant/procurement-intake';
const routingPath = '/v1/assistant/routing';
const sid = '00000000-0000-4000-8000-000000000001';
const base = `${root}/${sid}`;
const panelProps = { sessionId: sid, requestRef: { kind: 'approval', id: 'request-1' } };
const capabilities = capabilityFixture({ businesses: employeeBusinesses });
type Api = (path: string, init?: RequestInit) => Promise<any>;
const wrappers = new Set<VueWrapper>();

beforeEach(() => localStorage.removeItem(storageKey));
afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers.clear();
  vi.restoreAllMocks();
  vi.useRealTimers();
  localStorage.removeItem(storageKey);
});

async function open(api: Api, conversationId?: string) {
  const wrapper = mount(Assistant, { props: { api, conversationId, capabilities }, attachTo: document.body });
  wrappers.add(wrapper);
  await flushPromises();
  return wrapper;
}

const button = (w: VueWrapper, text: string) => w.findAll('button').find(b => b.text() === text)!;
const toggle = (w: VueWrapper) => w.get<HTMLButtonElement>('button[aria-label="深度思考"]');
const posts = (calls: [string, RequestInit?][]) => calls.filter(([, init]) => init?.method === 'POST')
  .map(([path, init]) => ({ path, key: new Headers(init!.headers).get('Idempotency-Key'), body: JSON.parse(String(init!.body)) }));
const say = async (w: VueWrapper, text: string) => {
  await w.get('textarea').setValue(text);
  await w.get('form').trigger('submit');
  await flushPromises();
};

it('switches only local preference and restores it in both composers without changing form controls', async () => {
  const api = vi.fn<Api>(async path => path === base ? view() : { items: [] });
  const entry = await open(api);
  expect(entry.get('.start form.composer-card textarea').attributes('aria-label')).toBe('直接说要办的事');
  expect(entry.find('.start form [role="radiogroup"]').exists()).toBe(false);
  expect(toggle(entry).attributes()).toMatchObject({ type: 'button', 'aria-pressed': 'false' });
  expect(toggle(entry).get('[aria-hidden="true"]').exists()).toBe(true);
  expect(toggle(entry).text()).toContain('快速思考');
  await toggle(entry).trigger('click');
  expect(toggle(entry).attributes('aria-pressed')).toBe('true');
  expect(toggle(entry).text()).toContain('深度思考');
  expect(localStorage.getItem(storageKey)).toBe('deep');
  expect(api.mock.calls).toEqual([[root]]);
  entry.unmount();
  wrappers.delete(entry);

  const conversation = await open(api, sid);
  const card = conversation.get(`form.conv-foot[data-conversation-id="${sid}"] > .col > .composer-card`);
  expect(card.get('label.sr-only + textarea#assistant-input + .composer-bar').exists()).toBe(true);
  expect(card.get('textarea').attributes('maxlength')).toBe('4000');
  expect(toggle(conversation).attributes('aria-pressed')).toBe('true');
  for (const [label, type, reason] of [
    ['查证本轮需求', 'button', 'assistant-investigate-block'],
    ['保存本轮需求', 'button', 'assistant-save-send-block'],
    ['发送并查证', 'submit', 'assistant-save-send-block'],
  ]) {
    expect(button(conversation, label).attributes()).toMatchObject({ type, 'aria-describedby': reason });
    expect(conversation.findAll(`#${reason}`)).toHaveLength(1);
    expect(conversation.get(`#${reason}`).text()).not.toBe('');
  }
  expect(posts(api.mock.calls)).toEqual([]);
});

it('falls back from corrupt or throwing storage and still toggles in memory', async () => {
  localStorage.setItem(storageKey, '{bad}');
  const api = vi.fn<Api>(async () => ({ items: [] }));
  const corrupt = await open(api);
  expect(toggle(corrupt).attributes('aria-pressed')).toBe('false');
  vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked'); });
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked'); });
  const blocked = await open(api);
  expect(toggle(blocked).attributes('aria-pressed')).toBe('false');
  await toggle(blocked).trigger('click');
  expect(toggle(blocked).attributes('aria-pressed')).toBe('true');
  expect(posts(api.mock.calls)).toEqual([]);
});

it.each([
  [{ assistant_model: { available: true }, supports_thinking_mode: false }, '直接说要办的事', '说明需求'],
  [{ assistant_model: { available: false }, supports_thinking_mode: true }, '采购咨询或办理', '申请采购 ci-seat 2 席'],
])('disables explicitly unavailable mode and omits the field without erasing deep preference (%j)', async (listing, label, text) => {
  localStorage.setItem(storageKey, 'deep');
  const api = vi.fn<Api>(async path => path === root ? { items: [], ...listing } : { status: 'not_handled' });
  const w = await open(api);
  expect(w.get('textarea').attributes('aria-label')).toBe(label);
  expect(toggle(w).element.disabled).toBe(true);
  expect(toggle(w).attributes('aria-pressed')).toBe('false');
  await toggle(w).trigger('click');
  await say(w, text);
  expect(posts(api.mock.calls)).toEqual([{ path: intakePath, key: null, body: {
    content: text, context: [], ...(listing.assistant_model.available ? { unified: true } : {}),
  } }]);
  expect(localStorage.getItem(storageKey)).toBe('deep');
});

it('handles Ctrl/Cmd+Enter on the actual forms, not plain Enter, repeats, or IME; blocks while busy', async () => {
  let release!: (value: any) => void;
  const api = vi.fn<Api>(async path => path === root ? { items: [], assistant_model: { available: true } }
    : new Promise(resolve => { release = resolve; }));
  const entry = await open(api);
  const input = entry.get('textarea');
  await input.trigger('keydown', { key: 'Enter', ctrlKey: true }); // Empty form
  await input.setValue('第一行\n第二行');
  for (const opts of [{}, { shiftKey: true }, { ctrlKey: true, isComposing: true },
    { metaKey: true, keyCode: 229 }, { ctrlKey: true, repeat: true }]) {
    await input.trigger('keydown', { key: 'Enter', ...opts });
  }
  expect(posts(api.mock.calls)).toEqual([]);
  await input.trigger('keydown', { key: 'Enter', ctrlKey: true });
  expect(toggle(entry).element.disabled).toBe(true);
  expect(button(entry, '发送').attributes('disabled')).toBeDefined();
  await toggle(entry).trigger('click');
  await input.trigger('keydown', { key: 'Enter', metaKey: true });
  expect(localStorage.getItem(storageKey)).toBeNull();
  expect(posts(api.mock.calls).map(p => p.body)).toEqual([{ content: '第一行\n第二行', context: [], unified: true }]);
  release({ status: 'not_handled' });
  await flushPromises();
  expect(toggle(entry).element.disabled).toBe(false);

  const f = conversationFixture();
  const w = await open(f.api, sid);
  await w.get('textarea').setValue('查证接收人');
  await w.get('textarea').trigger('keydown', { key: 'Enter', metaKey: true });
  await flushPromises();
  expect(posts(f.api.mock.calls).map(p => p.path)).toEqual([base + '/turns', base + '/runs']);
});

it('resumes legacy routing across modes until confirmed; only an explicit new route gets a new key', async () => {
  let routingCalls = 0;
  const api = vi.fn<Api>(async (path, init) => {
    if (path === root) return { items: [] }; // Legacy listing: unknown, not explicitly false
    if (path === '/v1/policies/search') return { items: [] };
    if (path !== routingPath || init?.method !== 'POST') throw new Error('unexpected request');
    routingCalls++;
    if (routingCalls === 1) throw new Error('response lost');
    if (routingCalls === 2) return { kind: 'unknown', reason: 'assistant_routing_in_progress_or_interrupted' };
    return { kind: 'policy' };
  });
  const w = await open(api);
  await toggle(w).trigger('click');
  const text = '加班调休怎样计算';
  await say(w, text);
  const [first] = posts(api.mock.calls);
  expect(first).toEqual({ path: routingPath, key: expect.any(String), body: { text, thinking_mode: 'deep' } });
  await toggle(w).trigger('click');
  expect(posts(api.mock.calls)).toEqual([first]);
  await say(w, text);
  await say(w, text);
  await say(w, text);
  const [,, , search, fresh, freshSearch] = posts(api.mock.calls);
  expect(posts(api.mock.calls).slice(0, 3)).toEqual([first, first, first]);
  expect(search).toEqual({ path: '/v1/policies/search', key: null, body: { query: text } });
  expect(fresh).toEqual({ path: routingPath, key: expect.any(String), body: { text } });
  expect(fresh.key).not.toBe(first.key);
  expect(freshSearch).toEqual(search);
});

it('uses the selected route key and its deep snapshot for scoped bootstrap, not the later toggle', async () => {
  const api = vi.fn<Api>(async (path, init) => {
    if (path === root) return init?.method ? { id: sid, version: 0 } : { items: [] };
    if (path === routingPath) return { kind: 'business', business: 'onboarding', second: 'procurement', can_scope_choice: true };
    if (path === base + '/turns') return { version: 1 };
    if (path === base + '/runs') return {};
    throw new Error('unexpected request ' + path);
  });
  const w = await open(api);
  const text = '安排新员工账号，以及补订软件';
  await toggle(w).trigger('click');
  await say(w, text);
  await toggle(w).trigger('click');
  await button(w, '入职资源').trigger('click');
  await flushPromises();
  const [routing, creation, turn, run] = posts(api.mock.calls);
  expect(routing.body).toEqual({ text, thinking_mode: 'deep' });
  expect(creation.body).toEqual({ business_type: 'onboarding' });
  expect(turn.body).toEqual({ turn_key: expect.any(String), content: text, expected_version: 0, routing_key: routing.key, thinking_mode: 'deep' });
  expect(run.body).toEqual({ turn_key: turn.body.turn_key, expected_version: 1, thinking_mode: 'deep' });
});

it('freezes each intake and bootstrap mode independently and replays the exact nested create and turns', async () => {
  let turnCalls = 0;
  const api = vi.fn<Api>(async (path, init) => {
    if (path === root) return init?.method ? { id: sid, version: 8 } : { items: [], assistant_model: { available: true }, supports_thinking_mode: true };
    const body = JSON.parse(String(init?.body));
    if (path === intakePath) return body.intake_key
      ? { intent: 'procurement_start', status: 'ready', action: 'start_procurement', intake_key: 'child', requirement: { item_id: 'ci-seat' } }
      : { intent: 'procurement_start', status: 'clarify', action: 'clarify', intake_key: 'parent', ask: { question: '需要多少席？' } };
    if (path === base + '/turns') {
      if (++turnCalls === 2) throw new Error('second turn receipt lost');
      return { version: body.expected_version + 1 };
    }
    throw new Error('unexpected request ' + path);
  });
  const w = await open(api);
  await say(w, '采购 ci-seat');
  await toggle(w).trigger('click');
  await say(w, '2 席');
  const [parent, child, create, original, reply] = posts(api.mock.calls);
  expect(parent).toEqual({ path: intakePath, key: null, body: { content: '采购 ci-seat', context: [], unified: true } });
  expect(child).toEqual({ path: intakePath, key: null, body: {
    content: '2 席', context: ['采购 ci-seat'], unified: true, intake_key: 'parent', thinking_mode: 'deep',
  } });
  expect(create).toEqual({ path: root, key: expect.any(String), body: { business_type: 'procurement', procurement_intake: {
    ...child.body, intake_key: 'child',
  } } });
  const facts = { procurement_item_id: 'ci-seat' };
  expect(original.body).toEqual({ content: '采购 ci-seat', expected_version: 8, turn_key: expect.any(String), intake_key: 'parent', facts });
  expect(reply.body).toEqual({ content: '2 席', expected_version: 9, turn_key: expect.any(String), intake_key: 'child', facts, thinking_mode: 'deep' });
  await toggle(w).trigger('click');
  expect(posts(api.mock.calls)).toHaveLength(5);
  await button(w, '重试保存会话').trigger('click');
  await flushPromises();
  expect(posts(api.mock.calls).slice(5)).toEqual([create, original, reply]);
  expect(w.emitted('select')).toEqual([[sid]]);
});

it('uses deep on first manual bootstrap but never on an empty manual create or an inquiry', async () => {
  const api = vi.fn<Api>(async (path, init) => {
    if (path === root) return init?.method ? { id: sid, version: 0 } : { items: [] };
    if (path === base + '/turns') return { version: 1 };
    if (path === base + '/runs') return {};
    if (path === '/v1/assistant/inquiries') return { status: 'empty', topic: 'directory_price' };
    throw new Error('unexpected request ' + path);
  });
  const w = await open(api);
  await toggle(w).trigger('click');
  await say(w, '查询采购目录');
  await w.get('[data-business="procurement"]').trigger('click');
  await button(w, '新建办理会话').trigger('click');
  await flushPromises();
  await w.get('textarea').setValue('办理离职交接');
  await w.get('[data-business="offboarding"]').trigger('click');
  await button(w, '新建办理会话').trigger('click');
  await flushPromises();
  const [inquiry, empty, manual, turn, run] = posts(api.mock.calls);
  expect(inquiry).toEqual({ path: '/v1/assistant/inquiries', key: null, body: { topic: 'directory_price', text: '查询采购目录' } });
  expect(empty.body).toEqual({ business_type: 'procurement' });
  expect(manual.body).toEqual({ business_type: 'offboarding' });
  expect(turn.body).toEqual({ content: '办理离职交接', expected_version: 0, turn_key: expect.any(String), thinking_mode: 'deep' });
  expect(run.body).toEqual({ expected_version: 1, turn_key: turn.body.turn_key, thinking_mode: 'deep' });
});

function view(turns: any[] = []) {
  return { id: sid, business_type: 'offboarding', version: turns.length, turns: [...turns],
    expires_at: '2099-01-01T00:00:00Z', current_revision: null, latest_run: null, proposals: [], submissions: [] };
}

function conversationFixture({ failTurn = false, failRun = false } = {}) {
  const saved: any[] = [];
  const api = vi.fn<Api>(async (path, init) => {
    if (path === root) return { items: [], supports_thinking_mode: true };
    if (path === base) return view(saved);
    if (init?.method !== 'POST') return { items: [] };
    const body = JSON.parse(String(init.body));
    if (path === base + '/turns') {
      let turn = saved.find(t => t.turn_key === body.turn_key);
      if (!turn) saved.push(turn = { ...body, version: saved.length + 1 });
      if (failTurn) { failTurn = false; throw new Error('turn result lost'); }
      return turn;
    }
    if (path === base + '/runs') {
      if (failRun) { failRun = false; throw new Error('run result lost'); }
      return {};
    }
    throw new Error('unexpected write ' + path);
  });
  return { api, saved };
}

it('keeps the original turn body and combined run deep across an uncertain save and a mode change', async () => {
  const { api, saved } = conversationFixture({ failTurn: true });
  const w = await open(api, sid);
  await toggle(w).trigger('click');
  await say(w, '查证接收人');
  const [first] = posts(api.mock.calls);
  expect(first).toEqual({ path: base + '/turns', key: null, body: {
    content: '查证接收人', expected_version: 0, turn_key: expect.any(String), thinking_mode: 'deep',
  } });
  await toggle(w).trigger('click');
  await w.get('textarea').setValue('新内容');
  expect(button(w, '发送并查证').attributes('disabled')).toBeDefined();
  await w.get('textarea').trigger('keydown', { key: 'Enter', ctrlKey: true });
  expect(posts(api.mock.calls)).toEqual([first]);
  await say(w, '查证接收人');
  expect(posts(api.mock.calls)).toEqual([first, first, { path: base + '/runs', key: null, body: {
    turn_key: first.body.turn_key, expected_version: 1, thinking_mode: 'deep',
  } }]);
  expect(saved).toHaveLength(1);
});

it('does not run from save alone; independent first investigate uses current mode then recovers the same run', async () => {
  const { api } = conversationFixture({ failRun: true });
  const w = await open(api, sid);
  await w.get('textarea').setValue('保存交接需求');
  await button(w, '保存本轮需求').trigger('click');
  await flushPromises();
  const [save] = posts(api.mock.calls);
  expect(posts(api.mock.calls)).toEqual([{ path: base + '/turns', key: null, body: {
    content: '保存交接需求', expected_version: 0, turn_key: expect.any(String),
  } }]);
  expect(w.text()).toContain('最新一轮已保存，还没查证');
  await toggle(w).trigger('click');
  await button(w, '查证本轮需求').trigger('click');
  await flushPromises();
  await toggle(w).trigger('click');
  const run = { path: base + '/runs', key: null, body: { expected_version: 1, turn_key: save.body.turn_key, thinking_mode: 'deep' } };
  expect(posts(api.mock.calls)).toEqual([save, run]);
  await button(w, '查证本轮需求').trigger('click');
  await flushPromises();
  expect(posts(api.mock.calls)).toEqual([save, run, run]);
});

const facts = (version: string) => ({ fact_version: version, events: [], actions: [], has_more: false,
  cursor: 'opaque', facts: { progress: { label: '当前进度' }, corrections: [] } });

it('keeps explanation version, key and mode through uncertainty, then changes key only on an explicit changed-mode request', async () => {
  let request = 0;
  const api = vi.fn<Api>(async (_, init) => {
    if (!init?.method) return facts('v1');
    request++;
    if (request === 1) throw new Error('receipt lost');
    if (request === 2) return { reason: 'explanation_in_progress_or_interrupted' };
    return { mode: 'model', message: '当前仍需等待' };
  });
  const w = mount(FollowupPanel, { props: { ...panelProps, api, thinkingMode: 'deep' } });
  wrappers.add(w);
  await flushPromises();
  const explain = async () => { await button(w, '解释当前进度').trigger('click'); await flushPromises(); };
  await explain();
  const [first] = posts(api.mock.calls);
  expect(first).toEqual({ path: `${base}/followup/approval/request-1/explanations`, key: expect.any(String), body: { fact_version: 'v1', thinking_mode: 'deep' } });
  await w.setProps({ thinkingMode: 'fast' });
  expect(posts(api.mock.calls)).toEqual([first]);
  await explain();
  await explain();
  await explain();
  const [, , , changed] = posts(api.mock.calls);
  expect(posts(api.mock.calls).slice(0, 3)).toEqual([first, first, first]);
  expect(changed).toEqual({ path: first.path, key: expect.any(String), body: { fact_version: 'v1' } });
  expect(changed.key).not.toBe(first.key);
  await explain();
  expect(posts(api.mock.calls).at(-1)).toEqual(changed);
  expect(api.mock.calls.filter(([, init]) => !init?.method).every(call => call.length === 1)).toBe(true);
});

it.each([
  ['network failure', new Error('follow-up read failed')],
  ['invalid cursor', Object.assign(new Error('assistant_followup_resync_required'), { code: 'assistant_followup_resync_required' })],
])('preserves the uncertain explanation across an immediate GET %s and a same-version refresh', async (_, readFailure) => {
  let reads = 0, writes = 0;
  const api = vi.fn<Api>(async (_path, init) => {
    if (init?.method === 'POST') {
      if (++writes === 1) throw new Error('receipt lost');
      return { mode: 'model', message: '原键结果' };
    }
    if (++reads === 2) throw readFailure;
    return facts('v1');
  });
  const w = mount(FollowupPanel, { props: { ...panelProps, api, thinkingMode: 'deep' } });
  wrappers.add(w);
  await flushPromises();
  await button(w, '解释当前进度').trigger('click');
  await flushPromises();
  const [first] = posts(api.mock.calls);
  expect(first.body).toEqual({ fact_version: 'v1', thinking_mode: 'deep' });
  expect(api.mock.calls).toHaveLength(3);
  expect(w.find('.followup-status').exists()).toBe(false);
  expect(button(w, '解释当前进度')).toBeUndefined();
  await w.setProps({ thinkingMode: 'fast' });
  await button(w, '刷新办理进度').trigger('click');
  await flushPromises();
  expect(api.mock.calls[3]).toEqual([`${base}/followup/approval/request-1`]);
  expect(posts(api.mock.calls)).toEqual([first]);
  await button(w, '解释当前进度').trigger('click');
  await flushPromises();
  expect(posts(api.mock.calls)).toEqual([first, first]);
  expect(w.text()).toContain('原键结果');
});

it.each(['identity', 'target'])('clears the uncertain explanation when the %s changes', async (scope) => {
  let writes = 0;
  const api = vi.fn<Api>(async (_path, init) => {
    if (init?.method !== 'POST') return facts('v1');
    if (++writes === 1) throw new Error('receipt lost');
    return { mode: 'model', message: '新范围结果' };
  });
  const w = mount(FollowupPanel, { props: { ...panelProps, api, thinkingMode: 'deep' } });
  wrappers.add(w);
  await flushPromises();
  await button(w, '解释当前进度').trigger('click');
  await flushPromises();
  const originalToken = token.value;
  try {
    if (scope === 'identity') token.value = 'other-user';
    else await w.setProps({ requestRef: { kind: 'approval', id: 'request-2' } });
    await w.setProps({ thinkingMode: 'fast' });
    expect(w.find('.followup-status').exists()).toBe(false);
    await button(w, '刷新办理进度').trigger('click');
    await flushPromises();
    await button(w, '解释当前进度').trigger('click');
    await flushPromises();
    const [first, next] = posts(api.mock.calls);
    expect(next.key).not.toBe(first.key);
    expect(next.body).toEqual({ fact_version: 'v1' });
  } finally {
    token.value = originalToken;
  }
});

it('discards stale explanation and defaults a standalone panel to fast; new facts require a fresh key', async () => {
  vi.useFakeTimers();
  let release!: (result: any) => void;
  let version = 'v1';
  const api = vi.fn<Api>(async (_, init) => init?.method
    ? new Promise(resolve => { release = resolve; }) : facts(version));
  const w = mount(FollowupPanel, { props: { ...panelProps, api } });
  wrappers.add(w);
  await flushPromises();
  await button(w, '解释当前进度').trigger('click');
  version = 'v2';
  await vi.advanceTimersByTimeAsync(3000);
  release({ mode: 'model', message: '旧事实内容' });
  await flushPromises();
  expect(w.text()).not.toContain('旧事实内容');
  await button(w, '解释当前进度').trigger('click');
  const [first, next] = posts(api.mock.calls);
  expect(first.body).toEqual({ fact_version: 'v1' });
  expect(next.body).toEqual({ fact_version: 'v2' });
  expect(next.key).not.toBe(first.key);
  release({ mode: 'model', message: '新事实内容' });
  await flushPromises();
  expect(w.text()).toContain('新事实内容');
});
