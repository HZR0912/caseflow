import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import { reactive } from 'vue';
import Procurement from '../src/ProcurementAssistant.vue';

const SAVE = '保存采购草稿';
const PREVIEW = '取得报价并预演新方案';
const SUGGEST = '按此建议生成办理单';
const RETRY = '按原键重试';
const ADD = '增加方案商品';
const button = (w: Pick<VueWrapper, 'findAll'>, text: string) => w.findAll('button').find(b => b.text() === text)!;
const disabled = (w: VueWrapper, text: string) => (button(w, text).element as HTMLButtonElement).disabled;
const reason = (w: VueWrapper, text: string) => button(w, text).element.nextElementSibling?.textContent;
const row = (id: string, sku: string | null, quantity = 2, people: string[] = [], reuse?: string) =>
  ({line_id: id, item_id: sku, quantity, assignee_ids: people, reuse});
const ci = row('L4', 'ci');
const options = {
  people: [{id: 'emp', display_name: '甲'}, {id: 'peer', display_name: '乙'}],
  catalog: [{item_id: 'ci', name: '构建工具'}, {item_id: 'repo', name: '代码托管'}],
  requests: [], licenses: [],
};
const wrappers: VueWrapper[] = [];
const panes: HTMLElement[] = [];
afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
  while (panes.length) panes.pop()!.remove();
});

async function form(extra: Record<string, any> = {}, plan: any = null, config: {
  lineEdit?: boolean;
  conversation?: Record<string, any>;
  options?: Record<string, any>;
  write?: (endpoint: string, body: any) => any;
  sidepane?: boolean;
} = {}) {
  const requirement = {intent: 'start', purpose: '研发', lines: [ci], deferred_assignment: true, ...extra};
  const conversation = reactive({id: 's', version: 0, submissions: [], turns: [{version: 0, content: '先买后分配'}],
    requirement_state: requirement, ...config.conversation});
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    const endpoint = path.split('/').at(-1)!;
    if (endpoint === 'procurement-options') return {...options, requirement_state: conversation.requirement_state,
      version: conversation.version, line_edit_allowed: config.lineEdit ?? true, stock_plan: plan, ...config.options};
    const body = JSON.parse(String(init?.body));
    return config.write ? config.write(endpoint, body) : endpoint === 'turns' ? {version: 1}
      : endpoint === 'procurement-prepare' ? {status: 'ready', request: {business_type: 'procurement'}} : {};
  });
  const pane = config.sidepane ? document.createElement('aside') : undefined;
  if (pane) { document.body.append(pane); panes.push(pane); }
  const w = mount(Procurement, {props: {api, conversation, ...(pane ? {
    sidepane: true, draftTarget: pane, refreshKey: 0,
    onVersionSynced: ({version}: {version: number}) => { conversation.version = version; },
  } : {})}});
  wrappers.push(w);
  await flushPromises();
  const posts = () => api.mock.calls.filter(([, init]) => init?.method === 'POST');
  const bodies = () => posts().map(([path, init]) => [path.split('/').at(-1), JSON.parse(String(init!.body))]);
  return {w, posts, bodies, api, conversation, pane};
}

it.each([[], ['emp'], ['emp', 'peer']])('previews a deferred two-seat first request with roster %j', async (...args) => {
  const people = args.filter((name): name is string => typeof name === 'string');
  const assigned = people.length;
  const {w, bodies} = await form({lines: [{...ci, assignee_ids: people}]}, {status: 'ready',
    lines: [{item_id: 'ci', quantity: 2, reuse: 0, purchase: 2}],
    assignment_lines: [{line_id: 'L4', item_id: 'ci', quantity: 2, assigned, pending: 2 - assigned, status: 'ready'}],
  });
  expect(w.text()).toContain(`已指定 ${assigned}/2 席`);
  expect(w.text()).not.toContain('工作台');
  expect(disabled(w, PREVIEW)).toBe(false);
  expect(disabled(w, SUGGEST)).toBe(false);
  expect(bodies()).toEqual([]);
  await button(w, assigned === 1 ? SUGGEST : PREVIEW).trigger('click');
  await flushPromises();
  expect(bodies().map(([endpoint]) => endpoint)).toEqual(['turns', 'procurement-prepare', 'proposals']);
  expect(bodies()[1][1]).toEqual({expected_version: 1});
  const draft = JSON.parse(bodies()[0][1].facts.procurement_draft);
  expect(draft.lines[0]).toEqual({item_id: 'ci', quantity: 2, assignee_ids: people, reuse: false});
});

it.each([
  [{purpose: ''}, null, '采购用途不能为空', false],
  [{lines: [row('L4', null)]}, null, '未选择授权目录商品', true],
  [{lines: [ci, row('L9', 'ci')]}, null, '商品重复', true],
  [{lines: [row('L4', 'ci', 1)]}, null, '单席空名单会按本人办理，请先明确使用人', false],
  [{deferred_assignment: false}, null, '还需明确 2 位使用人', false],
  [{lines: [row('L4', 'ci', 2, ['emp'], 'preferred'), row('L9', 'repo', 2, ['emp', 'peer'])]},
    {status: 'assignees_pending', assignment_lines: [{item_id: 'ci', quantity: 2, assigned: 1, pending: 1,
      status: 'assignees_pending', reason: '本行复用 2 席，实名使用人还差 1 位。'}]}, '实名使用人还差 1 位', false],
  [{budget_cents: 0}, {status: 'over_budget', total_cents: 100, budget_cents: 0, excess_cents: 100}, '超过预算', false],
  [{}, {status: 'condition_not_met', error_code: 'assistant_procurement_condition_not_met'}, '未满足', false],
  [{}, {status: 'assistant_observation_changed_new_proposal_required', error_code: 'assistant_observation_changed_new_proposal_required'}, '复查', false],
  [{}, {status: 'inventory_unavailable', error_code: 'assistant_procurement_inventory_incomplete'}, '无法核实可复用席位', false],
])('shows eligibility near both quote actions (%j %j)', async (extra, plan, expected, saveDisabled) => {
  const {w, posts} = await form(extra, plan);
  expect(disabled(w, SAVE)).toBe(saveDisabled);
  for (const action of [PREVIEW, SUGGEST]) {
    expect(disabled(w, action)).toBe(true);
    expect(reason(w, action)).toContain(expected);
    await button(w, action).trigger('click');
  }
  if (plan?.status !== 'inventory_unavailable') expect(w.text()).not.toContain('无法核实可复用席位');
  expect(posts()).toEqual([]);
});

it('repairs a pending and duplicated draft in one save by stable ID; hard reuse remains locked', async () => {
  const {w, bodies} = await form({lines: [row('L12', 'ci', 2, [], 'required'), row('L3', 'ci'),
    row('L21', null, 2, [], 'preferred')], ask: {type: 'item', question: '请选择'}});
  const fields = w.findAll('fieldset');
  expect(fields.map(f => f.get('legend').text())).toEqual(['商品 1 · L12', '商品 2 · L3', '商品 3 · L21']);
  expect(fields[0].get<HTMLInputElement>('input[type=checkbox]').element.disabled).toBe(true);
  expect(fields[0].text()).toContain('硬性复用要求');
  await button(fields[1] as unknown as VueWrapper, '移除此商品').trigger('click');
  await fields[2].get('select[aria-label="选择商品"]').setValue('repo');
  await fields[2].get('input[type=number]').setValue('3');
  await fields[2].get('select[multiple]').setValue(['peer']);
  await fields[2].get('input[type=checkbox]').setValue(false);
  await w.get('label > input:not([type])').setValue('新用途');
  expect(disabled(w, SAVE)).toBe(false);
  expect(disabled(w, PREVIEW)).toBe(true);
  await button(w, SAVE).trigger('click');
  await flushPromises();
  expect(bodies()).toEqual([['turns', {turn_key: expect.stringMatching(/^[\da-f-]{36}$/), expected_version: 0,
    content: '更新采购草稿', procurement_line_edit: {edits: [{op: 'remove', line_id: 'L3'}, {op: 'update',
      line_id: 'L21', item_id: 'repo', quantity: 3, assignee_ids: ['peer'], reuse: false}], purpose: '新用途'}}]]);
});

it('shows and allows cancelling preferred reuse even when reuse_mode is stale', async () => {
  const {w, bodies} = await form({lines: [{...ci, reuse_mode: 'none', reuse: 'preferred'}]});
  const checkbox = w.get<HTMLInputElement>('fieldset input[type=checkbox]');
  expect(checkbox.element.checked).toBe(true);
  expect(checkbox.element.disabled).toBe(false);
  await checkbox.setValue(false);
  expect(checkbox.element.checked).toBe(false);
  await button(w, SAVE).trigger('click');
  await flushPromises();
  expect(bodies()).toEqual([['turns', {turn_key: expect.any(String), expected_version: 0,
    content: '更新采购草稿', procurement_line_edit: {edits: [{op: 'update', line_id: 'L4', reuse: false}]}}]]);
});

it.each([
  {reuse_mode: 'none', reuse: 'required'},
  {reuse_mode: 'required', reuse: 'preferred'},
  {reuse_mode: 'preferred', shortfall_policy: 'block'},
  {reuse_mode: 'none', reuse: true, hard_condition: true},
])('keeps required reuse checked and locked (%j)', async flags => {
  const {w} = await form({lines: [{...ci, ...flags}]});
  const checkbox = w.get<HTMLInputElement>('fieldset input[type=checkbox]');
  expect(checkbox.element.checked).toBe(true);
  expect(checkbox.element.disabled).toBe(true);
  expect(w.get('fieldset').text()).toContain('此行有硬性复用要求，不能取消。');
});

it('keeps an existing duplicate repairable in steps and uses top reset for the last row', async () => {
  const {w, bodies} = await form({lines: [ci, row('L7', 'ci'), row('L9', 'ci')], ask: {type: 'line'}});
  await w.findAll('fieldset')[2].get('button').trigger('click');
  expect(disabled(w, SAVE)).toBe(false);
  await button(w, SAVE).trigger('click');
  await flushPromises();
  expect(bodies()[0][1].procurement_line_edit.edits).toEqual([{op: 'remove', line_id: 'L9'}]);
  const single = await form();
  expect(single.w.find('fieldset button').exists()).toBe(false);
  expect(single.w.text()).toContain('顶部“重置草稿”并确认');
  await single.w.get('label > input:not([type])').setValue('新用途');
  await button(single.w, SAVE).trigger('click');
  await flushPromises();
  expect(single.bodies()[0][1].procurement_line_edit).toEqual({edits: [], purpose: '新用途'});
});

it('does not unlock ordinary line editing on restored, batch, or submitted drafts', async () => {
  const restored = await form({}, null, {conversation: {active_since_version: 3}});
  expect(restored.w.get<HTMLSelectElement>('fieldset select').element.disabled).toBe(true);
  const batch = await form({}, null, {options: {onboarding_batch: {members: [], item_ids: []}}});
  expect(batch.w.get<HTMLSelectElement>('fieldset select').element.disabled).toBe(true);
  const submitted = await form({}, null, {conversation: {submissions: [{}]}});
  expect(disabled(submitted.w, SAVE)).toBe(true);
  expect(reason(submitted.w, PREVIEW)).toContain('原申请已提交');
  expect(submitted.posts()).toEqual([]);
});

it.each([
  ['assistant_procurement_condition_not_met', 0, undefined, '未满足'],
  ['assistant_procurement_draft_requirement_changed', 0, undefined, '草稿'],
  ['assistant_observation_changed_new_proposal_required', 0, 'invalidate-proposal', '复查'],
  ['assistant_version_conflict', 2, 'conflict', '会话已有更新'],
  ['assistant_procurement_condition_not_met', 2, 'conflict', '会话已有更新'],
])('classifies %s at server version %s without echoing raw messages', async (code, current, event, text) => {
  const failure = Object.assign(new Error('raw_private_payload'), {status: 409, code, current_version: current});
  const {w} = await form({}, null, {write: () => { throw failure; }});
  await w.get('label > input:not([type])').setValue('保留使用人的更改');
  await button(w, SAVE).trigger('click');
  await flushPromises();
  expect(w.get('[role=alert]').text()).toContain(text);
  expect(w.text()).not.toContain('raw_private_payload');
  expect(w.text()).not.toContain(code);
  expect(w.emitted('invalidate-proposal')).toEqual(event === 'invalidate-proposal' ? [[]] : undefined);
  expect(w.emitted('conflict')).toEqual(event === 'conflict' ? [[failure, {scope: 'conversation', expectedVersion: 0}]] : undefined);
  expect(w.emitted('version-synced')).toBeUndefined();
  expect(w.get<HTMLInputElement>('label > input:not([type])').element.value).toBe('保留使用人的更改');
});

it('replays only the original line-edit bytes after an unknown result, never a fresh write or quote', async () => {
  const write = vi.fn().mockRejectedValueOnce(new TypeError('Failed to fetch')).mockResolvedValueOnce({version: 1});
  const {w, posts} = await form({}, null, {write});
  await w.get('label > input:not([type])').setValue('原用途修改');
  await button(w, SAVE).trigger('click');
  await flushPromises();
  expect(reason(w, SAVE)).toContain('原写入结果待核对');
  expect(disabled(w, SUGGEST)).toBe(true);
  expect(disabled(w, PREVIEW)).toBe(true);
  await button(w, RETRY).trigger('click');
  await flushPromises();
  expect(posts()).toEqual([posts()[0], posts()[0]]);
  expect(posts()).toHaveLength(2);
  expect(w.emitted('conflict')).toBeUndefined();
});

it.each([SAVE, PREVIEW])('adds a managed catalog row by versioned command through %s', async action => {
  const official = {intent: 'start', purpose: '研发', deferred_assignment: true,
    lines: [ci, row('L15', 'repo', 1, ['peer'])]};
  const {w, bodies} = await form({}, null, {write: (endpoint, body) => {
    if (endpoint === 'turns') return body.procurement_line_edit
      ? {version: 1, requirement_state: official} : {version: 2};
    if (endpoint === 'procurement-prepare') return {status: 'ready', request: {business_type: 'procurement'}};
    return {};
  }});
  await button(w, ADD).trigger('click');
  const newRow = w.findAll('fieldset')[1];
  expect(newRow.get('option[value=ci]').attributes('disabled')).toBeDefined();
  expect(disabled(w, SAVE)).toBe(true);
  expect(disabled(w, PREVIEW)).toBe(true);
  await newRow.get('select[aria-label="选择商品"]').setValue('repo');
  await newRow.get('select[multiple]').setValue(['peer']);
  expect(disabled(w, action)).toBe(false);
  await button(w, action).trigger('click');
  await flushPromises();
  const requests = bodies();
  expect(requests[0]).toEqual(['turns', {content: '更新采购草稿', turn_key: expect.any(String), expected_version: 0,
    procurement_line_edit: {edits: [{op: 'add', item_id: 'repo', quantity: 1, assignee_ids: ['peer']}]}}]);
  expect(w.findAll('legend').map(legend => legend.text())).toEqual(['商品 1 · L4', '商品 2 · L15']);
  if (action === SAVE) {
    expect(requests).toHaveLength(1);
  } else {
    expect(requests.map(([endpoint]) => endpoint)).toEqual(['turns', 'turns', 'procurement-prepare', 'proposals']);
    expect(requests[1][1].expected_version).toBe(1);
    expect(requests[1][1].turn_key).not.toBe(requests[0][1].turn_key);
    expect(JSON.parse(requests[1][1].facts.procurement_draft).lines).toEqual([
      {item_id: 'ci', quantity: 2, assignee_ids: [], reuse: false},
      {item_id: 'repo', quantity: 1, assignee_ids: ['peer'], reuse: false},
    ]);
    expect(requests[2][1]).toEqual({expected_version: 2});
    expect(requests[3][1].expected_version).toBe(2);
  }
});

it('removes unsaved add rows locally, keeps the last saved row and enforces the five-row cap', async () => {
  const {w, posts} = await form();
  for (let i = 0; i < 4; i++) await button(w, ADD).trigger('click');
  expect(w.findAll('fieldset')).toHaveLength(5);
  expect(disabled(w, ADD)).toBe(true);
  expect(reason(w, ADD)).toContain('最多可保留五项商品');
  expect(w.findAll('fieldset')[0].find('button').exists()).toBe(false);
  await button(w.findAll('fieldset')[4], '移除此商品').trigger('click');
  expect(w.findAll('fieldset')).toHaveLength(4);
  expect(disabled(w, ADD)).toBe(false);
  expect(posts()).toEqual([]);
});

it('adds to an authoritative single-row draft before lines are materialized, but not to an unmanaged legacy draft', async () => {
  const legacy = {intent: 'start', purpose: '研发', deferred_assignment: true, lines: undefined, item_id: 'ci', quantity: 2};
  const numbered = {...legacy, line_id: 'L2'};
  const {w, bodies} = await form(legacy, null, {lineEdit: true, options: {requirement_state: numbered},
    write: () => ({version: 1, requirement_state: {...legacy, lines: [numbered, row('L3', 'repo', 1, ['peer'])]}})});
  expect(w.get('legend').text()).toBe('商品 1 · L2');
  expect(disabled(w, ADD)).toBe(false);
  await button(w, ADD).trigger('click');
  const newRow = w.findAll('fieldset')[1];
  await newRow.get('select[aria-label="选择商品"]').setValue('repo');
  await newRow.get('select[multiple]').setValue(['peer']);
  await button(w, SAVE).trigger('click');
  await flushPromises();
  expect(bodies()).toEqual([['turns', {content: '更新采购草稿', turn_key: expect.any(String), expected_version: 0,
    procurement_line_edit: {edits: [{op: 'add', item_id: 'repo', quantity: 1, assignee_ids: ['peer']}]}}]]);
  expect(w.findAll('legend').map(legend => legend.text())).toEqual(['商品 1 · L2', '商品 2 · L3']);
  const unmanaged = await form(legacy, null, {lineEdit: false});
  expect(disabled(unmanaged.w, ADD)).toBe(true);
  expect(reason(unmanaged.w, ADD)).toContain('请在对话中说明商品和席位数');
});

it('does not quote when the save receipt requires reconfirming a condition', async () => {
  const {w, bodies} = await form({}, null, {write: () => ({version: 1, requirement_state: {purpose: '研发',
    lines: [ci, row('L15', 'repo', 1, ['peer'])], ask: {type: 'condition'}}})});
  await button(w, ADD).trigger('click');
  const newRow = w.findAll('fieldset')[1];
  await newRow.get('select[aria-label="选择商品"]').setValue('repo');
  await newRow.get('select[multiple]').setValue(['peer']);
  await button(w, PREVIEW).trigger('click');
  await flushPromises();
  expect(bodies().map(([endpoint]) => endpoint)).toEqual(['turns']);
  expect(w.text()).toContain('本轮未取正式报价');
});

it.each([
  [{status: 'over_budget', total_cents: 5500, budget_cents: 100, excess_cents: 5400}, /新增应付 .*55\.00，预算上限 .*1\.00，超过预算 .*54\.00/],
  [{status: 'condition_not_met'}, /不满足原采购条件/],
  [{status: 'topup_required'}, /需要明确是否同意补买缺口/],
  [{status: 'inventory_unavailable'}, /无法核实可复用席位/],
])('shows the blocked result in the teleported right pane and unlocks on quantity change (%j)', async (plan, text) => {
  const {pane, bodies} = await form({budget_cents: 100}, null, {sidepane: true,
    write: endpoint => endpoint === 'turns' ? {version: 1} : plan});
  const right = new DOMWrapper(pane!);
  const preview = button(right, PREVIEW);
  await preview.trigger('click');
  await flushPromises();
  expect(preview.attributes('disabled')).toBeDefined();
  expect(preview.element.nextElementSibling?.getAttribute('role')).toBe('status');
  expect(preview.element.nextElementSibling?.textContent).toMatch(text);
  await preview.trigger('click');
  expect(bodies().map(([endpoint]) => endpoint)).toEqual(['turns', 'procurement-prepare']);
  await right.get('input[type=number]').setValue('3');
  expect(preview.attributes('disabled')).toBeUndefined();
  expect(right.text()).not.toMatch(text);
});

it('invalidates the old budget result when a newer budget is read back with unchanged product rows', async () => {
  const {pane, w, conversation} = await form({budget_cents: 100}, null, {sidepane: true,
    write: endpoint => endpoint === 'turns' ? {version: 1} : {status: 'over_budget', total_cents: 5500, budget_cents: 100, excess_cents: 5400}});
  const right = new DOMWrapper(pane!);
  await button(right, PREVIEW).trigger('click');
  await flushPromises();
  expect(right.text()).toContain('超过预算');
  conversation.version = 2;
  Object.assign(conversation.requirement_state, {budget_cents: 6000});
  await w.setProps({refreshKey: 1});
  await flushPromises();
  expect(right.text()).not.toContain('超过预算');
  expect(button(right, PREVIEW).attributes('disabled')).toBeUndefined();
});

const budgetBlock = {status: 'over_budget', total_cents: 5500, budget_cents: 100, excess_cents: 5400};

it.each(['another conversation', 'discarding local edits'])('loads the authoritative stock plan after %s, even at the same draft version', async change => {
  const readback: Record<string, any> = {};
  const {w, pane, conversation, api} = await form({budget_cents: 100}, null, {sidepane: true, options: readback,
    write: endpoint => endpoint === 'turns' ? {version: 1} : budgetBlock});
  const right = new DOMWrapper(pane!);
  await button(right, PREVIEW).trigger('click');
  await flushPromises();
  expect(right.text()).toContain('超过预算');

  readback.stock_plan = {status: 'inventory_unavailable'};
  if (change === 'another conversation') {
    await w.setProps({conversation: {...conversation, id: 'other'}});
  } else {
    await right.get('input[type=number]').setValue('3');
    expect(button(right, PREVIEW).attributes('disabled')).toBeUndefined();
    await button(right, '放弃未保存修改').trigger('click');
    expect(right.get<HTMLInputElement>('input[type=number]').element.value).toBe('2');
    expect(right.text()).not.toContain('超过预算');
    await w.setProps({refreshKey: 1});
  }
  await flushPromises();
  expect(api.mock.calls.at(-1)?.[0]).toContain(`/${change === 'another conversation' ? 'other' : 's'}/procurement-options`);
  expect(right.text()).not.toContain('超过预算');
  const preview = button(right, PREVIEW);
  expect(preview.attributes('disabled')).toBeDefined();
  expect(preview.element.nextElementSibling?.getAttribute('role')).toBe('status');
  expect(preview.element.nextElementSibling?.textContent).toContain('无法核实可复用席位');
});
