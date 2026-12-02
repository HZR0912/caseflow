import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import ProcurementAssistant from '../src/ProcurementAssistant.vue';

const ci = {item_id: 'ci-seat', quantity: 2, assignee_ids: ['emp', 'hr'], reuse: false};
const repo = {item_id: 'repo-seat', quantity: 1, assignee_ids: ['emp'], reuse: false};
const person = (id: string) => ({ id, display_name: id, department_id: 'eng' });
const button = (w: ReturnType<typeof mount>, label: string) => w.findAll('button').find(b => b.text() === label)!;

function ordinaryFixture(state: Record<string, unknown>, content = '采购席位', explanation?: unknown) {
  const request = { business_type: 'procurement', purpose: '研发', lines: [ci, repo] };
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.endsWith('/turns')) return {version: 2};
    if (path.endsWith('/procurement-prepare')) return {status: 'ready', lines: [], request};
    if (path.endsWith('/proposals')) return {};
    return {catalog: [{item_id: 'ci-seat', name: 'CI'}, {item_id: 'repo-seat', name: 'Repo'}],
      people: ['emp', 'hr'].map(person), licenses: [], requests: []};
  });
  const conversation = {id: 's', version: 1, submissions: [], requirement_state: state, turns: [{content, version: 1}]};
  const w = mount(ProcurementAssistant, {props: {api, conversation, explanation}});
  return {w, api, conversation, request};
}

it('restores authoritative multiple lines and sends only draft fields through the existing preview path', async () => {
  const {w, api, request} = ordinaryFixture({intent: 'start', item_id: ci.item_id, quantity: ci.quantity,
    purpose: '研发', draft: {purpose: '旧用途', lines: [ci]}, lines: [ci, {...repo, topup: 'none'}]});
  try {
    await flushPromises();
    expect(w.findAll<HTMLSelectElement>('select[aria-label="选择商品"]').map(s => s.element.value)).toEqual(['ci-seat', 'repo-seat']);
    await button(w, '取得报价并预演新方案').trigger('click');
    await flushPromises();
    const posts = api.mock.calls.filter(([, init]) => init?.method === 'POST');
    expect(posts.map(([path]) => path.split('/').at(-1))).toEqual(['turns', 'procurement-prepare', 'proposals']);
    const body = (index: number) => JSON.parse(String(posts[index][1]?.body));
    expect(JSON.parse(body(0).facts.procurement_draft)).toMatchObject({lines: [ci, repo], purpose: '研发'});
    expect(JSON.parse(body(0).facts.procurement_draft).lines).toEqual([ci, repo]);
    expect(body(1)).toEqual({expected_version: 2});
    expect(body(2)).toMatchObject({expected_version: 2, request});
  } finally { w.unmount(); }
});

it('explains the duplicate purchase refusal before submission', async () => {
  const {w, api, request} = ordinaryFixture({intent: 'start', purpose: '研发', lines: [ci]});
  try {
    await flushPromises();
    const code = 'procurement_lead_exception_explanation_required';
    api.mockResolvedValueOnce({version: 2}).mockResolvedValueOnce({status: 'ready', lines: [], request})
      .mockRejectedValueOnce(Object.assign(new Error(code), {status: 409, code}));
    await button(w, '取得报价并预演新方案').trigger('click');
    await flushPromises();
    const alert = w.get('[role=alert]').text();
    expect(alert).toContain('本部门已有同款采购');
    expect(alert).toContain('例外业务说明');
    expect(alert).toContain('重新取得报价');
    expect(alert).not.toContain(code);
    expect(api.mock.calls.map(([path]) => path.split('/').at(-1))).toEqual([
      'procurement-options', 'turns', 'procurement-prepare', 'proposals',
    ]);
  } finally { w.unmount(); }
});

it('restores the budget refusal read-only and clears it when only the budget changes', async () => {
  const state = {intent: 'start', purpose: '研发', lines: [ci], budget_cents: 10000};
  const over = {status: 'over_budget', total_cents: 11000, budget_cents: 10000, excess_cents: 1000};
  const options = {people: ['emp', 'hr'].map(person), catalog: [{item_id: 'ci-seat', name: 'CI'}], licenses: [], requests: []};
  const api = vi.fn(async (_path: string, _init?: RequestInit) => ({...options, stock_plan: over as typeof over | null}));
  const conversation = {id: 's', version: 2, submissions: [], turns: [{content: '采购席位'}], requirement_state: state};
  const w = mount(ProcurementAssistant, {props: {conversation, api}});
  try {
    await flushPromises();
    const status = w.findAll('[role=status]').map(x => x.text()).join(' ');
    expect(status).toMatch(/新增应付\s*[^\d]*110\.00，预算上限\s*[^\d]*100\.00，超过预算\s*[^\d]*10\.00。原需求数量已保留/);
    api.mockResolvedValueOnce({...options, stock_plan: null});
    await w.setProps({conversation: {...conversation, version: 3, requirement_state: {...state, budget_cents: 11000}}});
    await flushPromises();
    expect(w.text()).not.toContain('超过预算');
    expect(api.mock.calls.map(([path, init]) => [path.split('/').at(-1), init?.method ?? 'GET'])).toEqual([
      ['procurement-options', 'GET'], ['procurement-options', 'GET'],
    ]);
  } finally { w.unmount(); }
});

it('preserves local edits when the baseline is unchanged and asks before using a conflicting refresh', async () => {
  const state = {intent: 'start', purpose: '原用途', lines: [ci]};
  const {w, api, conversation} = ordinaryFixture(state);
  try {
    await flushPromises();
    const purpose = () => w.get<HTMLInputElement>('label input:not([type])');
    await purpose().setValue('本地用途');
    await w.setProps({conversation: {...conversation, version: 2}});
    await flushPromises();
    expect(purpose().element.value).toBe('本地用途');
    await w.setProps({conversation: {...conversation, version: 3, requirement_state: {...state, purpose: '服务端用途', lines: [ci, repo]}}});
    await flushPromises();
    expect(w.text()).toContain('本地编辑与最新会话有冲突');
    expect(purpose().element.value).toBe('本地用途');
    expect(button(w, '保存采购草稿').attributes('disabled')).toBeDefined();
    await button(w, '保留我的编辑').trigger('click');
    expect(purpose().element.value).toBe('本地用途');
    expect(w.findAll('fieldset')).toHaveLength(2);
    await button(w, '保存采购草稿').trigger('click');
    await flushPromises();
    const saved = JSON.parse(String(api.mock.calls.find(([path]) => path.endsWith('/turns'))?.[1]?.body));
    expect(saved.expected_version).toBe(3);
    expect(JSON.parse(saved.facts.procurement_draft)).toMatchObject({lines: [ci, repo], purpose: '本地用途'});
  } finally { w.unmount(); }
});

it('an add-product choice appends one row without overwriting the saved first line', async () => {
  const {w} = ordinaryFixture({intent: 'start', item_id: ci.item_id, quantity: ci.quantity,
    purpose: '研发', draft: {purpose: '研发', lines: [ci]}}, '再加一份其他商品', {
    ask: {type: 'item', question: '追加哪件商品？', options: [{value: 'repo-seat', label: 'Repo'}]},
  });
  try {
    await flushPromises();
    const choose = button(w, 'Repo');
    await Promise.all([choose.trigger('click'), choose.trigger('click')]);
    expect(w.findAll<HTMLSelectElement>('select[aria-label="选择商品"]').map(s => s.element.value)).toEqual(['ci-seat', 'repo-seat']);
    expect(w.findAll<HTMLInputElement>('input[type="number"]').map(input => input.element.value)).toEqual(['2', '1']);
  } finally { w.unmount(); }
});

it('merges an added server line without losing local recipients or unlocking the original item', async () => {
  const state = {intent: 'start', purpose: '研发', lines: [ci]};
  const {w, conversation} = ordinaryFixture(state);
  try {
    await flushPromises();
    await w.get('select[multiple]').setValue(['hr']);
    await w.setProps({conversation: {...conversation, version: 2, requirement_state: {...state, lines: [ci, repo]}}});
    await flushPromises();
    expect(w.find('[aria-label="采购草稿冲突"]').exists()).toBe(false);
    const rows = w.findAll('fieldset');
    expect(rows).toHaveLength(2);
    expect(Array.from(rows[0].get<HTMLSelectElement>('select[multiple]').element.selectedOptions, o => o.value)).toEqual(['hr']);
    expect(rows[0].get<HTMLSelectElement>('select[aria-label="选择商品"]').element.disabled).toBe(true);
    expect(rows[0].findAll('button').some(b => b.text() === '移除此商品')).toBe(false);
  } finally { w.unmount(); }
});

it('saves all three requested seats with just the known recipient and never quotes', async () => {
  const requirement = { intent: 'start', quantity: 3, item_id: 'ci-seat', purpose: '研发' };
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.endsWith('/turns')) return { version: 2 };
    return { requirement_state: requirement, catalog: [{item_id: 'ci-seat', name: 'CI'}],
      people: [{id: 'emp', display_name: '张三', department_id: 'eng'}], licenses: [], requests: [] };
  });
  const w = mount(ProcurementAssistant, { props: { api, conversation: {
    id: 's', version: 1, submissions: [], requirement_state: requirement,
    turns: [{ content: '办三席 ci-seat，用于研发，已确认张三', version: 1 }],
  } } });
  await flushPromises();
  await w.findAll('button').find(b => b.text() === '保存采购草稿')!.trigger('click');
  await flushPromises();
  expect(api.mock.calls.map(([path]) => path)).toEqual([
    '/v1/assistant/conversations/s/procurement-options', '/v1/assistant/conversations/s/turns',
  ]);
  const body = JSON.parse(api.mock.calls[1][1]!.body as string);
  expect(JSON.parse(body.facts.procurement_draft).lines[0]).toMatchObject({
    item_id: 'ci-seat', quantity: 3, assignee_ids: ['emp'],
  });
  expect(w.text()).toContain('还有 2 席待指定');
  w.unmount();
});

it('shows a checked reuse shortfall before the recipient roster is complete', async () => {
  const requirement = { intent: 'start', quantity: 3, item_id: 'ci-seat', purpose: '研发', reuse: 'preferred', assignee_ids: ['emp'] };
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path.endsWith('/turns')) return { version: 2 };
    if (path.endsWith('/procurement-prepare')) return { status: 'topup_required', lines: [
      {item_id: 'ci-seat', quantity: 3, reuse: 2, purchase: 1},
    ] };
    return { requirement_state: requirement, catalog: [{item_id: 'ci-seat', name: 'CI'}],
      people: [{id: 'emp', display_name: '张三', department_id: 'eng'}], licenses: [], requests: [] };
  });
  const w = mount(ProcurementAssistant, { props: { api, conversation: {
    id: 's', version: 1, submissions: [], requirement_state: requirement, turns: [{ content: '办 3 席' }],
  } } });
  await flushPromises();
  await w.findAll('button').find(b => b.text() === '保存采购草稿')!.trigger('click');
  await flushPromises();
  const check = api.mock.calls.find(([path]) => path.endsWith('/procurement-prepare'));
  expect(JSON.parse(check![1]!.body as string)).toEqual({expected_version: 2, quote: false});
  expect(w.text()).toContain('缺口 1 席');
  expect(w.text()).toContain('尚未为缺口取正式报价');
  expect(api.mock.calls.some(([path]) => path.endsWith('/proposals'))).toBe(false);
  w.unmount();
});
