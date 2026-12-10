import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import Followup from '../src/FollowupPanel.vue';
import Procurement from '../src/ProcurementAssistant.vue';
import { capabilityFixture } from './capability-fixture';

const wrappers: VueWrapper[] = [];
const track = <T extends VueWrapper>(wrapper: T) => { wrappers.push(wrapper); return wrapper; };
const initialHash = window.location.hash;
afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
  window.location.hash = initialHash;
});
const button = (w: VueWrapper, text: string) => w.findAll('button').find(b => b.text() === text);
const writes = (calls: [string, RequestInit?][]) => calls.filter(([, init]) => init?.method && init.method !== 'GET');
const path = '/v1/assistant/conversations/s';
const prepareLabel = '取得报价并预演新方案';
const discardLabel = '放弃未保存修改';
const options = {
  self_id: 'emp', people: [{id: 'emp', display_name: '张三', department_id: 'rd'},
    {id: 'peer', display_name: '李四', department_id: 'rd'}],
  catalog: [{item_id: 'ci', name: '构建席位'}, {item_id: 'design', name: '设计席位'}],
  licenses: [], requests: [],
};
const conversation = (version = 4, extra = {}) => ({id: 's', business_type: 'procurement', version,
  event_cursor: `cursor-${version}`, turns: [{version, turn_key: 'initial', content: '为我采购'}],
  submissions: [], proposals: [], ...extra});
const modelSelection = {item_ids: ['ci'], quantity: 1, assignee_ids: [], purpose: '基线用途'};
const modelAsk = {self_reference: true, ask: {type: 'person', question: '指定使用人',
  options: [{value: 'emp', label: '张三'}, {value: 'peer', label: '李四'}]}};
const purpose = (w: VueWrapper) => w.get<HTMLInputElement>('label > input:not([type])');
const exception = (w: VueWrapper) => w.findAll<HTMLInputElement>('label > input:not([type])')[1];

it('discards a local choice and form edits without sending anything or advancing the conversation', async () => {
  const api = vi.fn(async (_p: string, _i?: RequestInit) => options);
  const state = conversation();
  const original = JSON.stringify(state);
  const w = track(mount(Procurement, {props: {api, conversation: state, modelSelection, explanation: modelAsk}}));
  await flushPromises();
  expect(button(w, discardLabel)).toBeUndefined();
  expect(w.text()).toContain('使用人按"为我"认定');
  await button(w, '李四')!.trigger('click');
  await purpose(w).setValue('误改用途');
  await exception(w).setValue('误填理由');
  await w.get('select[aria-label="选择商品"]').setValue('design');
  await w.get('input[type="number"]').setValue('2');
  await w.get('input[type="checkbox"]').setValue(false);
  expect(w.get('[data-testid="procurement-sentence"]').text()).toContain('设计席位 2 席（使用人 李四），用途：误改用途');
  expect(w.emitted('draft-dirty')).toEqual([[true]]);
  await button(w, discardLabel)!.trigger('click');
  await flushPromises();
  expect(purpose(w).element.value).toBe('基线用途');
  expect(exception(w).element.value).toBe('');
  expect(w.get<HTMLInputElement>('input[type="checkbox"]').element.checked).toBe(true);
  expect(w.text()).toContain('使用人按"为我"认定');
  expect(w.get('[data-testid="procurement-sentence"]').text()).toContain('构建席位 1 席（使用人 张三），用途：基线用途');
  expect(button(w, discardLabel)).toBeUndefined();
  expect(w.emitted('draft-dirty')).toEqual([[true], [false]]);
  expect(w.emitted('version-synced')).toBeUndefined();
  expect(w.emitted('changed')).toBeUndefined();
  expect(JSON.stringify(state)).toBe(original);
  expect(api.mock.calls).toEqual([[`${path}/procurement-options`]]);
});

function withDraft(version: number, count: number, savedReason: string) {
  const lines = [{item_id: 'ci', quantity: count, assignee_ids: ['emp'], reuse: false}];
  return conversation(version, {requirement_state: {intent: 'start', purpose: `远端 ${count}`, lines,
    draft: {lines, exception_reason: savedReason}}});
}

it('uses the latest conflict remote, not the old baseline or a merge, and clears preview and quote state', async () => {
  const api = vi.fn(async (_p: string, _i?: RequestInit) => ({...options,
    stock_plan: {status: 'over_budget', lines: [], total_cents: 200, budget_cents: 100, excess_cents: 100},
  }));
  const w = track(mount(Procurement, {props: {api, conversation: withDraft(4, 1, '旧理由')}}));
  await flushPromises();
  await w.get('input[type="number"]').setValue('3');
  await exception(w).setValue('本地误填');
  await button(w, '增加方案商品')!.trigger('click');
  const latest = withDraft(5, 2, '服务端已保存理由');
  await w.setProps({conversation: latest});
  await flushPromises();
  expect(w.find('[aria-label="采购草稿冲突"]').exists()).toBe(true);
  expect(w.text()).toContain('超过预算');
  expect(w.get<HTMLInputElement>('input[type="number"]').element.value).toBe('3');
  await button(w, '使用最新已保存稿')!.trigger('click');
  expect(w.find('[aria-label="采购草稿冲突"]').exists()).toBe(false);
  expect(w.findAll('fieldset')).toHaveLength(1);
  expect(w.get<HTMLInputElement>('input[type="number"]').element.value).toBe('2');
  expect(purpose(w).element.value).toBe('远端 2');
  expect(exception(w).element.value).toBe('服务端已保存理由');
  expect(w.text()).not.toContain('超过预算');
  expect(w.emitted('draft-dirty')?.at(-1)).toEqual([false]);
  expect(w.emitted('version-synced')).toBeUndefined();
  expect(latest).toMatchObject({version: 5, event_cursor: 'cursor-5', turns: [{version: 5}]});
  expect(api.mock.calls).toEqual([[`${path}/procurement-options`], [`${path}/procurement-options`]]);
});

it('does not allow local discard in flight or when the write outcome is unknown', async () => {
  let loseResponse!: (e: Error) => void;
  const failure = new Promise<never>((_, reject) => { loseResponse = reject; });
  const api = vi.fn(async (p: string, _i?: RequestInit) => p.endsWith('/turns') ? failure : options);
  const w = track(mount(Procurement, {props: {api, conversation: conversation(), modelSelection, explanation: modelAsk}}));
  await flushPromises();
  await purpose(w).setValue('发送中的用途');
  expect(button(w, discardLabel)).toBeDefined();
  await button(w, prepareLabel)!.trigger('click');
  expect(button(w, discardLabel)).toBeUndefined();
  loseResponse(new Error('response lost'));
  await flushPromises();
  expect(button(w, discardLabel)).toBeUndefined();
  expect(purpose(w).element.disabled).toBe(true);
  expect(purpose(w).element.value).toBe('发送中的用途');
  expect(w.text()).toContain('原写入结果待核对');
  await w.setProps({conversation: conversation(5), modelSelection: {...modelSelection, purpose: '并发远端用途'}});
  await flushPromises();
  expect(w.find('[aria-label="采购草稿冲突"]').exists()).toBe(true);
  expect(button(w, '使用最新已保存稿')).toBeUndefined();
  expect(button(w, '保留我的编辑')?.attributes('disabled')).toBeDefined();
  const first = writes(api.mock.calls);
  expect(first.map(([p]) => p)).toEqual([`${path}/turns`]);
  await button(w, '按原键重试')!.trigger('click');
  await flushPromises();
  expect(writes(api.mock.calls)).toEqual([first[0], first[0]]);
  expect(w.emitted('version-synced')).toBeUndefined();
});

it.each([[422, 'validation_error'], [409, 'assistant_version_conflict_reload_required']])(
  'allows local discard after definitive rejection of the turn (%s)', async (status, code) => {
    const api = vi.fn(async (p: string, _init?: RequestInit) => {
      if (p.endsWith('/turns')) throw Object.assign(new Error('写前拒绝'), {status, code});
      return options;
    });
    const state = conversation();
    const w = track(mount(Procurement, {props: {api, conversation: state, modelSelection, explanation: modelAsk}}));
    await flushPromises();
    await purpose(w).setValue('待放弃用途');
    await button(w, prepareLabel)!.trigger('click');
    await flushPromises();
    expect(w.get('[role="alert"]').text()).toContain('写前拒绝');
    expect(button(w, '按原键重试')).toBeUndefined();
    const before = api.mock.calls.slice();
    expect(writes(before).map(([p]) => p)).toEqual([`${path}/turns`]);
    await button(w, discardLabel)!.trigger('click');
    await flushPromises();
    expect(purpose(w).element.value).toBe('基线用途');
    expect(w.find('[role="alert"]').exists()).toBe(false);
    expect(state).toMatchObject({version: 4, event_cursor: 'cursor-4', turns: [{version: 4}]});
    expect(api.mock.calls).toEqual(before);
  },
);

it('leaves an ordinary unresolved ask in the conversation and saves an append choice as one versioned turn', async () => {
  const question = '还需明确追加商品';
  const turns = [{turn_key: 'append', version: 4, content: '追加一席',
    procurement_reply: question, append_item_question: {quantity: 1}}];
  const line = {item_id: 'ci', quantity: 1, assignee_ids: ['emp']};
  const api = vi.fn(async (p: string, init?: RequestInit) => {
    if (p === `${path}/turns` && init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      const reply = {turn_key: body.turn_key, version: 5, procurement_reply: '还需指定使用人'};
      turns.push({...body, ...reply});
      return reply;
    }
    if (p === path) return conversation(turns.at(-1)!.version, { turns: [...turns], requirement_state: {
      intent: 'start', lines: [line], ask: {type: 'item', question, options: []},
    }});
    if (p === `${path}/procurement-options`) return options;
    return {items: []};
  });
  const w = track(mount(Assistant, {props: {api, conversationId: 's', capabilities: capabilityFixture()}}));
  await flushPromises();
  expect(w.get('.conv-turns').text()).toContain(question);
  const picker = w.get('[data-ask-type="item"]');
  expect(picker.findAll('button').map(b => b.text())).toEqual(['设计席位']);
  expect(writes(api.mock.calls)).toEqual([]);
  await picker.get('button').trigger('click');
  await flushPromises();
  const turnsPosted = writes(api.mock.calls);
  expect(turnsPosted.map(([p]) => p)).toEqual([`${path}/turns`]);
  expect(JSON.parse(String(turnsPosted[0][1]?.body))).toEqual({turn_key: expect.any(String), expected_version: 4, content: 'design'});
  expect(w.get('.conv-turns').text()).toContain('还需指定使用人');
  expect(w.find('[data-ask-type="item"]').exists()).toBe(false);
});

it('does not turn an ordinary unresolved model ask into a local choice', async () => {
  const api = vi.fn(async (_p: string, _i?: RequestInit) => options);
  const w = track(mount(Procurement, {props: {api, conversation: conversation(4, {
    requirement_state: {intent: 'start', ask: 'assignee', lines: [{item_id: 'ci', quantity: 1}]},
  }), modelSelection, explanation: modelAsk}}));
  await flushPromises();
  expect(w.find('[data-ask-type]').exists()).toBe(false);
  expect(button(w, '保存采购草稿')?.attributes('disabled')).toBeDefined();
  expect(writes(api.mock.calls)).toEqual([]);
});

const requestRef = {kind: 'approval', id: 'original'};
const original = '#/workspace/requests/original';
const followup = `${path}/followup/approval/original`;
const tokenFor = (id: string) => ({id, label: '误导为直接办理', token: `token-${id}`});
const facts = (allowed: string[]) => ({progress: {state: 'blocked', label: '待核对'},
  plan_version: 'approved', allowed_actions: allowed.map(id => ({id})), business: {}, corrections: []});

it.each([
  ['open_request', '进入原办理流程核对'], ['reconcile', '进入原键核对'],
  ['review_remaining', '核对保留效果与原补正流程'],
])('allows %s to navigate only to the original request', async (id, label) => {
  const api = vi.fn(async (p: string, _init?: RequestInit) => p === followup ? {
    events: [], cursor: 'opaque', fact_version: 'v1',
    facts: facts([id, 'cancel', 'refund', 'revise']),
    actions: [id, 'cancel', 'refund', 'revise', 'open_request', 'reconcile'].map(tokenFor),
  } : {href: original, original_flow_required: true, fact_version: 'v1'});
  const w = track(mount(Followup, {props: {api, sessionId: 's', requestRef}}));
  await flushPromises();
  expect(w.findAll('.followup-action button').map(b => b.text())).toEqual([label]);
  expect(w.text()).toContain('以原详情或工作台核验为准');
  await button(w, label)!.trigger('click');
  await flushPromises();
  expect(window.location.hash).toBe(original);
  expect(api.mock.calls).toEqual([[followup], [`${followup}/actions/${id}`, {
    method: 'POST', body: JSON.stringify({token: `token-${id}`}),
  }]]);
});

it('ignores an action response that does not point to the bound original request', async () => {
  const api = vi.fn(async (p: string) => p === followup ? {
    events: [], facts: facts(['open_request']), fact_version: 'v1', actions: [tokenFor('open_request')],
  } : {href: '#/workspace/requests/another', original_flow_required: true, fact_version: 'v1'});
  const w = track(mount(Followup, {props: {api, sessionId: 's', requestRef}}));
  await flushPromises();
  await button(w, '进入原办理流程核对')!.trigger('click');
  await flushPromises();
  expect(window.location.hash).toBe(initialHash);
  expect(w.get('[role="alert"]').text()).toContain('未取得当前申请的原流程入口');
});

it.each([undefined, false, true])('gates revision preparation on original detail eligibility (%s)', async allowed => {
  const api = vi.fn(async (p: string, _init?: RequestInit) => {
    if (p === '/v1/approval-requests/original') return {can_revise: allowed};
    return {...options, requests: [{id: 'original', status: 'blocked'}]};
  });
  const w = track(mount(Procurement, {props: {api, conversation: conversation(4, {submissions: [{request_ref: requestRef}]}),
    initialRevisionOf: requestRef.id, modelSelection, explanation: modelAsk}}));
  await flushPromises();
  expect(Boolean(button(w, prepareLabel))).toBe(allowed === true);
  if (allowed !== true) {
    expect(w.get('a').attributes('href')).toBe(original);
    expect(w.text()).not.toContain('模型建议还差');
  }
  expect(api.mock.calls).toContainEqual(['/v1/approval-requests/original']);
  expect(writes(api.mock.calls)).toEqual([]);
});

it('returns to the baseline original without reading or writing on discard', async () => {
  const api = vi.fn(async (p: string, _init?: RequestInit) => {
    if (p.startsWith('/v1/approval-requests/')) return {can_revise: p.endsWith('/original')};
    return {...options, requests: [{id: 'original', status: 'blocked'}, {id: 'other', status: 'cancelled'}]};
  });
  const w = track(mount(Procurement, {props: {api, conversation: conversation(4, {submissions: [{request_ref: requestRef}]}),
    initialRevisionOf: requestRef.id, modelSelection, explanation: modelAsk}}));
  await flushPromises();
  const selector = w.get<HTMLSelectElement>('select[aria-label="原申请后继"]');
  await selector.setValue('other');
  await flushPromises();
  expect(button(w, prepareLabel)).toBeUndefined();
  const before = api.mock.calls.slice();
  await button(w, discardLabel)!.trigger('click');
  await flushPromises();
  expect(selector.element.value).toBe('original');
  expect(button(w, prepareLabel)).toBeDefined();
  expect(api.mock.calls).toEqual(before);
});

it('drops an original-eligibility cache when a same-version conversation changes', async () => {
  let allowed = true;
  let settle!: (value: {can_revise: boolean}) => void;
  const api = vi.fn(async (p: string, _init?: RequestInit) => {
    if (p === '/v1/approval-requests/original') {
      if (allowed) return {can_revise: true};
      return new Promise<{can_revise: boolean}>(resolve => { settle = resolve; });
    }
    return options;
  });
  const w = track(mount(Procurement, {props: {api, conversation: conversation(),
    initialRevisionOf: requestRef.id, modelSelection, explanation: modelAsk}}));
  await flushPromises();
  expect(button(w, prepareLabel)).toBeDefined();
  allowed = false;
  await w.setProps({conversation: conversation(4, {id: 'next'})});
  await flushPromises();
  expect(api.mock.calls).toContainEqual(['/v1/assistant/conversations/next/procurement-options']);
  expect(api.mock.calls.filter(([p]) => p === '/v1/approval-requests/original')).toHaveLength(2);
  expect(button(w, prepareLabel)).toBeUndefined();
  settle({can_revise: false});
  await flushPromises();
  expect(button(w, prepareLabel)).toBeUndefined();
  expect(w.get('a').attributes('href')).toBe(original);
  expect(writes(api.mock.calls)).toEqual([]);
});

it('rechecks original eligibility before any write if authority changed since display', async () => {
  let allowed = true;
  const api = vi.fn(async (p: string, _init?: RequestInit) => p.startsWith('/v1/approval-requests/') ?
    {can_revise: allowed} : options);
  const w = track(mount(Procurement, {props: {api, conversation: conversation(),
    initialRevisionOf: requestRef.id, modelSelection, explanation: modelAsk}}));
  await flushPromises();
  const prepare = button(w, prepareLabel)!;
  allowed = false;
  await prepare.trigger('click');
  await flushPromises();
  expect(api.mock.calls.filter(([p]) => p === '/v1/approval-requests/original')).toHaveLength(2);
  expect(writes(api.mock.calls)).toEqual([]);
  expect(button(w, prepareLabel)).toBeUndefined();
  expect(w.get('a').attributes('href')).toBe(original);
});
