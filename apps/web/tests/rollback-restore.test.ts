import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import DraftEditor from '../src/ProcurementAssistant.vue';
import Workspace from '../src/ProcurementPanel.vue';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const root = '/v1/assistant/conversations';
const sid = 'bfe4eead-0a02-4c88-b49d-4296cc37ebab';
const otherSid = '59afb268-fbcd-4a07-b55c-fa5236fcad2d';
const base = `${root}/${sid}`;
const restore = `${base}/procurement-draft/restore`;
const key1 = 'f555eb67-963f-430d-b593-065554bfe0e0';
const key3 = '15eb09a3-4b50-479b-b588-761ea59bd9f3';
const key8 = '174fae30-1d03-4ef6-9af0-518d2bbf2f48';
const key9 = '883dd30b-39d0-479d-9662-95fee2758a36';
const ci = { item_id: 'ci-seat', quantity: 2, assignee_ids: ['emp', 'peer'], reuse: false };
const options = {
  catalog: [{ item_id: 'ci-seat', name: 'CI' }, { item_id: 'old-seat', name: 'Old product' }],
  people: [{ id: 'emp', display_name: 'Employee' }, { id: 'peer', display_name: 'Peer' }], licenses: [], requests: [],
};
const oldDraft = { purpose: 'OLD FACT PURPOSE', lines: [{ item_id: 'old-seat', quantity: 5, assignee_ids: ['emp'] }], exception_reason: 'OLD EXCEPTION' };
const initialTurn = { version: 1, turn_key: key1, role: 'user', content: 'Old product, Employee, 5 席', procurement_reply: 'Old reply', facts: { procurement_draft: JSON.stringify(oldDraft) } };
const editedTurn = { version: 3, turn_key: key3, role: 'user', content: 'History edit' };
const ask = { version: 7, turn_key: 'followup', role: 'user', content: 'History follow-up, not an edit' };
const boundary = { version: 8, turn_key: key8, role: 'user', content: '采购草稿已还原', operation_kind: 'procurement_draft_restore' };
const finalTurn = { version: 9, turn_key: key9, role: 'user', content: 'Current visible turn' };
const requirement = { intent: 'start', purpose: 'Active purpose', lines: [ci] };
const targets = [
  { target: { initial: true }, version: 0 },
  { target: { turn_key: key1 }, version: 1 },
  { target: { turn_key: key3 }, version: 3 },
];
const view = (overrides: Record<string, unknown> = {}) => ({
  id: sid, business_type: 'procurement', version: 7, active_since_version: 0,
  expires_at: '2099-01-01T00:00:00Z', requirement_state: requirement,
  turns: [initialTurn, editedTurn, ask], active_turns: [initialTurn, editedTurn, ask],
  submissions: [], current_revision: 1, proposals: [{ revision: 1 }], latest_run: { turn_key: key1 },
  restore_targets: targets, undo_restore_target: { turn_key: key1 }, ...overrides,
});
const oldProposal = { revision: 1, available: true, proposal_digest: 'old', request: { purpose: oldDraft.purpose }, preview: {}, changed_fields: [], expires_at: '2099-01-01T00:00:00Z' };
const receipt = { version: 8, current_revision: null, turn_key: key8, event_cursor: 8, replayed: false };
const mounted: VueWrapper[] = [];
afterEach(() => { mounted.splice(0).forEach(w => w.unmount()); sessionStorage.clear(); });
const keep = <T extends VueWrapper>(w: T) => { mounted.push(w); return w; };
const button = (w: VueWrapper, label: string) => w.findAll('button').find(b => b.text() === label);
async function click(w: VueWrapper, label: string) {
  const target = button(w, label)!;
  expect(target?.attributes('disabled'), label).toBeUndefined();
  await target.trigger('click');
  await flushPromises();
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
function conversationFixture(next: ReturnType<typeof view>, replay = false, initial = view(), failFirstRestore = false) {
  let state = initial;
  let restoreCalls = 0;
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (path === restore && init?.method === 'POST') {
      state = next;
      if (++restoreCalls === 1 && failFirstRestore) throw new Error('Response lost');
      return { ...receipt, replayed: replay };
    }
    if (init?.method) throw new Error(`Unexpected write: ${path}`);
    if (path === root || path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path === base) return state;
    if (path.endsWith('/procurement-workspace')) return { version: state.version, draft: null, request_ref: null };
    if (path.endsWith('/procurement-options')) return { ...options, version: state.version };
    if (path.endsWith('/proposals/1')) return oldProposal;
    if (path.endsWith(`/runs/${key1}`)) return {
      status: 'stale', source_version: 1, turn_key: key1, usage: { model_calls: 1, tool_calls: 0 },
      result: { decision: { procurement_draft: { ...oldDraft, item_ids: ['old-seat'], quantity: 5, assignee_ids: ['emp'] } } },
    };
    throw new Error(`Unexpected read: ${path}`);
  });
  const w = keep(mount(Assistant, { props: { api, conversationId: sid,
    capabilities: capabilityFixture({ businesses: employeeBusinesses }) } }));
  return { w, api };
}
function editor(w: VueWrapper) { return w.getComponent(DraftEditor); }

it.each([
  ['撤销上次有效编辑', { turn_key: key1 }],
  ['还原到指定历史版本', { turn_key: key3 }],
  ['重置为空草稿', { initial: true }],
] as const)('uses the exact strict selector for %s and only reloads afterward', async (label, target) => {
  const isReset = 'initial' in target;
  const restored = view({ version: 8, active_since_version: 8, current_revision: null,
    turns: [initialTurn, editedTurn, ask, boundary], active_turns: [boundary], requirement_state: isReset ? {} : requirement });
  const { w, api } = conversationFixture(restored);
  await flushPromises();
  const history = w.get('[aria-label="采购草稿历史"]');
  expect(history.findAll('option').map(o => o.text())).toEqual(['选择版本', '版本 1', '版本 3']);
  if (target === undefined) throw new Error('missing target');
  if (label === '还原到指定历史版本') await history.get('select').setValue(key3);
  await click(w, label);
  const writes = api.mock.calls.filter(([, init]) => init?.method);
  expect(writes.map(([path]) => path)).toEqual([restore]);
  expect(JSON.parse(String(writes[0][1]?.body))).toEqual({ expected_version: 7, target });
  expect(new Headers(writes[0][1]?.headers).get('Idempotency-Key')).toMatch(/^[0-9a-f-]{36}$/);
  expect(api.mock.calls.filter(([path]) => path === base)).toHaveLength(2);
  expect(w.text()).toContain('History follow-up, not an edit');
  expect(w.text()).toContain('需求已更新');
  expect(w.text()).not.toContain('办理单已生成，请在办理单里核对并确认');
  expect(editor(w).props('conversation').turns).toEqual([boundary]);
  expect(editor(w).props('modelSelection')).toBeUndefined();
  if (isReset) {
    await w.get('[data-testid="assistant-open-draft"]').trigger('click');
    await flushPromises();
    const draft = w.get('[aria-label="采购方案编辑"]');
    expect(draft.get('select[aria-label="选择商品"]').element.value).toBe('');
    expect(draft.get<HTMLInputElement>('label input:not([type])').element.value).toBe('');
    expect(draft.get<HTMLSelectElement>('select[multiple]').element.selectedOptions).toHaveLength(0);
  }
  await click(w, '查看版本 1');
  expect(w.text()).toContain(oldDraft.purpose);
  expect(w.findAll('button').some(b => b.text().startsWith('确认并提交'))).toBe(false);
  expect(editor(w).props('conversation').current_revision).toBeNull();
});

it('rereads version 9 after replay of the version 8 receipt', async () => {
  const { w, api } = conversationFixture(view({ version: 9, active_since_version: 8, current_revision: null,
    turns: [initialTurn, editedTurn, ask, boundary, finalTurn], active_turns: [boundary, finalTurn],
    requirement_state: { ...requirement, purpose: 'NEWER PURPOSE' } }), true);
  await flushPromises();
  await click(w, '撤销上次有效编辑');
  expect(editor(w).props('conversation').version).toBe(9);
  expect(editor(w).props('conversation').requirement_state.purpose).toBe('NEWER PURPOSE');
  expect(w.text()).toContain('Current visible turn');
  expect(api.mock.calls.filter(([, init]) => init?.method)).toHaveLength(1);
});

it('retries an ambiguous restore with the original key and body, then reads the latest branch', async () => {
  const latest = view({ version: 9, active_since_version: 8, current_revision: null,
    turns: [initialTurn, boundary, finalTurn], active_turns: [boundary, finalTurn] });
  const { w, api } = conversationFixture(latest, true, view(), true);
  await flushPromises();
  await click(w, '撤销上次有效编辑');
  expect(w.get('[role=alert]').text()).toContain('请按原操作核对结果');
  expect(w.get('[role=alert]').text()).not.toContain('Response lost');
  await click(w, '重置为空草稿');
  expect(api.mock.calls.filter(([path]) => path === restore)).toHaveLength(1);
  await click(w, '撤销上次有效编辑');
  const writes = api.mock.calls.filter(([path]) => path === restore);
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual(writes[0]);
  expect(editor(w).props('conversation').version).toBe(9);
});

it('does not offer restore when the server exposes no targets', async () => {
  const { w, api } = conversationFixture(view(), false, view({ restore_targets: [], undo_restore_target: null }));
  await flushPromises();
  expect(w.find('[aria-label="采购草稿历史"]').exists()).toBe(false);
  expect(api.mock.calls.some(([, init]) => init?.method)).toBe(false);
});

it('rejects a response from an older options generation and one with a mismatched response version', async () => {
  const old = deferred<unknown>();
  const fresh = { ...options, version: 8 };
  const api = vi.fn().mockReturnValueOnce(old.promise).mockResolvedValueOnce(fresh)
    .mockResolvedValueOnce({ ...options, version: 8, requirement_state: { purpose: 'Wrong version' } });
  const w = keep(mount(DraftEditor, { props: { api, refreshKey: 1, conversation: view({ current_revision: null }) } }));
  await w.setProps({ refreshKey: 2, conversation: view({ version: 8, active_since_version: 8, current_revision: null,
    requirement_state: { ...requirement, purpose: 'NEW PURPOSE' }, turns: [initialTurn, boundary] }) });
  await flushPromises();
  const purpose = () => w.get<HTMLInputElement>('label input:not([type])').element.value;
  expect(purpose()).toBe('NEW PURPOSE');
  old.resolve({ ...options, version: 7, stock_plan: { status: 'condition_not_met' } });
  await flushPromises();
  expect(purpose()).toBe('NEW PURPOSE');
  expect(w.text()).not.toContain('当前可复用席位不满足条件');
  await w.setProps({ refreshKey: 3, conversation: view({ version: 9, active_since_version: 8, current_revision: null }) });
  await flushPromises();
  expect(w.get('[role=alert]').text()).toContain('不属于当前版本');
  expect(w.find('select[aria-label="选择商品"]').exists()).toBe(false);
});

it('does not consume a late preview or advance to proposals after a new branch loads', async () => {
  const pending = deferred<unknown>();
  let calls = 0;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith('/procurement-options')) return { ...options, version: ++calls === 1 ? 7 : 9 };
    if (path.endsWith('/turns')) return { version: 8 };
    if (path.endsWith('/procurement-prepare')) return pending.promise;
    throw new Error(`Unexpected ${init?.method} ${path}`);
  });
  const w = keep(mount(DraftEditor, { props: { api, conversation: view({ current_revision: null }) } }));
  await flushPromises();
  await click(w, '取得报价并预演新方案');
  expect(api.mock.calls.some(([path]) => path.endsWith('/procurement-prepare'))).toBe(true);
  await w.setProps({ conversation: view({ version: 9, active_since_version: 9, current_revision: null, requirement_state: {} }) });
  await flushPromises();
  pending.resolve({ status: 'ready', request: { purpose: 'OBSOLETE PREVIEW' } });
  await flushPromises();
  expect(w.text()).not.toContain('OBSOLETE PREVIEW');
  expect(api.mock.calls.some(([path]) => path.endsWith('/proposals'))).toBe(false);
});

it('drops the original workspace quote when a different conversation loads the same values', async () => {
  const pending = deferred<unknown>();
  const identity = { tenant: 'test', id: 'emp' };
  const saved = (version: number) => ({ version, request_ref: null,
    draft: { assignment_intent: 'buy_then_assign', budget_cents: 5000, purpose: 'Same demand', lines: [ci] } });
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith('/quote')) return pending.promise;
    if (path === `${base}/procurement-workspace`) return saved(7);
    if (path === `${root}/${otherSid}/procurement-workspace`) return saved(9);
    if (path.endsWith('/capabilities')) return { can_create: true };
    if (path.endsWith('/catalog')) return { items: options.catalog };
    if (path.endsWith('/people')) return { items: options.people, department_id: 'test' };
    if (path.endsWith('/threshold')) return { threshold_cents: 500000 };
    if (path.endsWith('/requests') || path.endsWith('/available-licenses')) return { items: [] };
    throw new Error(`Unexpected ${init?.method} ${path}`);
  });
  const w = keep(mount(Workspace, { props: { api, identity, conversationId: sid } }));
  await flushPromises();
  await click(w, '获取可信报价');
  expect(api.mock.calls.some(([path]) => path === `${base}/procurement-workspace/quote`)).toBe(true);
  await w.setProps({ conversationId: otherSid });
  await flushPromises();
  pending.resolve({ quote: 'obsolete', quote_id: 'OLD-QUOTE', item_id: 'ci-seat', quantity: 2, total_cents: 4000 });
  await flushPromises();
  expect(w.text()).toContain('已保存版本 9');
  expect(w.text()).not.toContain('OLD-QUOTE');
  expect(button(w, '确认报价并提交')?.attributes('disabled')).toBeDefined();
});
