import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Conversation from '../src/AssistantConversation.vue';
import Editor from '../src/ProcurementAssistant.vue';
import Workspace from '../src/ProcurementWorkspace.vue';
import { procurementWorkspacePath, workspaceAttemptSlot } from '../src/procurement-workspace-draft';
import { ApiError } from '../src/session';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const root = '/v1/assistant/conversations';
const sid = 'a8ad683a-d6b3-42e8-bb42-235bb22f78cc';
const nextSid = '593a7175-d98a-4c70-b957-7123fcbe7b5f';
const anchorKey = '92766888-dce9-4533-9e65-e7016a50d32f';
const cid = '050e03ac-9120-4cd1-b237-d3cd7fa23941';
const operation = `${root}/${sid}/procurement-successor-draft/discard`;
const workspace = procurementWorkspacePath(sid);
const source = { kind: 'approval', id: 'original-approval' };
const formal = { kind: 'approval', id: 'formal-successor' };
const identity = { tenant: 'test', id: 'employee' };
const slot = workspaceAttemptSlot(identity.tenant, identity.id, sid)!;
const oldDraft = {
  lines: [{ item_id: 'ci', quantity: 2, assignee_ids: ['employee'] }], purpose: 'old-purpose',
  revision_of: source.id, payment_proof: 'old-proof', correction_id: 'old-correction',
};
const oldTurn = {
  turn_key: anchorKey, version: 4, content: 'old revision', revision_draft: {
    parent_id: source.id, item_id: 'ci', purpose: 'old-purpose', target_quantity: 2, payment_proof: 'old-proof',
  }, facts: { procurement_draft: JSON.stringify(oldDraft) }, requirement_state: { draft: oldDraft },
};
const anchor = {
  draft_turn_key: anchorKey, draft_version: 4, source_request_id: source.id,
  correction_id: 'old-correction', proposal_revision: null,
};
const followup = { turn_key: 'follow-up', version: 5, content: '原单进度？', procurement_reply: '原申请已审批' };
const view = {
  id: sid, business_type: 'procurement', version: 5, expires_at: '2099-01-01T00:00:00Z',
  submissions: [{ request_ref: source }], current_revision: null, proposals: [], latest_run: null,
  turns: [oldTurn, followup], active_turns: [oldTurn, followup],
  active_successor: anchor, successor_discarded_since_version: 0,
};
const discarded = {
  ...view, version: 6, active_successor: null, successor_discarded_since_version: 6,
  requirement_state: { intent: true, draft: oldDraft },
};
const unfinished = { case: 'resumable', target: '原采购', business_type: 'procurement', request_ref: source,
  correction_id: 'old-correction', href: '#/procurement', done: [], remaining: ['分派'] };
const options = { self_id: identity.id, people: [{ id: identity.id, display_name: '同事' }],
  licenses: [], requests: [], catalog: [{ item_id: 'ci', name: '持续集成', vendor: 'Vendor' }] };
const original = { id: source.id, requester: identity.id, status: 'blocked', can_revise: true,
  snapshot: { procurement: { items: [] }, plan: { steps: [] } }, execution: { steps: [] }, corrections: [] };
const toUnmount: VueWrapper[] = [];
afterEach(() => {
  while (toUnmount.length) toUnmount.pop()!.unmount();
  sessionStorage.clear();
});
const error = (status: number, code: string, recovery?: any) => new ApiError(code, status, code, recovery);
function mountConversation(initial: any = view, override?: (p: string, init?: RequestInit) => any) {
  let detail = initial;
  const setDetail = (next: any) => { detail = next; };
  const api = vi.fn(async (p: string, init?: RequestInit) => {
    const response = await override?.(p, init);
    if (response !== undefined) return response;
    if (p === root && !init?.method) return { items: [{ id: sid, business_type: 'procurement' }] };
    if (p === `${root}/${sid}`) return detail;
    if (p === `${root}/${nextSid}`) return { ...discarded, id: nextSid };
    if (p.endsWith('/events')) return { items: [] };
    if (p.endsWith('/unfinished')) return { items: [unfinished] };
    if (p.endsWith('/identity')) return identity;
    if (p.endsWith('/procurement-options')) return { ...options, version: detail.version };
    if (p === `/v1/approval-requests/${source.id}`) return original;
    if (p === `${root}/${sid}/proposals/7`) return { revision: 7, confirmation_id: cid, available: false, preview: {} };
    throw new Error(`Unexpected ${init?.method || 'GET'} ${p}`);
  });
  const w = mount(Conversation, { props: { api, conversationId: sid,
    capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  toUnmount.push(w);
  return { w, api, setDetail };
}
function action(w: VueWrapper, label: string) {
  return w.findAll('button').find((b) => b.text() === label);
}
async function click(w: VueWrapper, label = '放弃本会话修订草稿') {
  const button = action(w, label);
  expect(button?.attributes('disabled'), label).toBeUndefined();
  expect(button, label).toBeDefined();
  await button!.trigger('click');
  await flushPromises();
}

it('uses the earlier active anchor, retries the exact discard attempt, and reloads after replay', async () => {
  const writes: RequestInit[] = [];
  const { w, api, setDetail } = mountConversation(view, (p, init) => {
    if (p !== operation) return;
    writes.push(init!);
    if (writes.length === 1) throw error(503, 'unavailable');
    setDetail(discarded);
    return { turn_key: new Headers(init!.headers).get('Idempotency-Key'), version: 6, current_revision: null, event_cursor: 9, replayed: true };
  });
  await flushPromises();
  expect(w.findComponent(Editor).props('revisionDraft')).toEqual(oldTurn.revision_draft);
  await click(w);
  expect(writes).toHaveLength(1);
  expect(w.findComponent(Editor).props('busy')).toBe(true);
  await click(w);
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual(writes[0]);
  expect(new Headers(writes[0].headers).get('Idempotency-Key')).toMatch(/^[\da-f-]{36}$/i);
  expect(JSON.parse(String(writes[0].body))).toEqual({ expected_version: 5, draft_turn_key: anchorKey });
  expect(api.mock.calls.filter(([p]) => p === `${root}/${sid}`)).toHaveLength(2);
  expect(w.findComponent(Editor).exists()).toBe(false);
  expect(w.text()).toContain('原申请未改动');
});

it.each([
  { scenario: 'an opened historical proposal', currentRevision: null },
  { scenario: 'an unrelated current proposal', currentRevision: 7 },
])('discards an unbound successor without looking up $scenario', async ({ currentRevision }) => {
  const digest = 'original-proposal-digest';
  const proposal = { revision: 7, confirmation_id: cid, available: false, preview: {}, proposal_digest: digest };
  const proposalPath = `${root}/${sid}/proposals/${proposal.revision}`;
  const originalSubmission = `${root}/${sid}/submissions/${cid}`;
  const initial = { ...view, current_revision: currentRevision, proposals: [{ revision: 7 }],
    submissions: [{ request_ref: source, proposal_digest: digest }] };
  const { w, api, setDetail } = mountConversation(initial, (p, init) => {
    if (p === proposalPath) return proposal;
    if (p === originalSubmission) return { request_ref: source };
    if (p !== operation) return;
    expect(JSON.parse(String(init?.body))).toEqual({ expected_version: 5, draft_turn_key: anchorKey });
    setDetail({ ...initial, ...discarded, current_revision: currentRevision, proposals: initial.proposals,
      submissions: initial.submissions });
    return { turn_key: anchorKey, version: 6, current_revision: currentRevision, event_cursor: 9, replayed: false };
  });
  await flushPromises();
  if (currentRevision === null) await click(w, '查看版本 7');
  expect(action(w, '已提交，看办理单')).toBeDefined();
  await click(w);
  const paths = api.mock.calls.map(([p]) => p);
  expect(paths.filter((p) => p === operation)).toHaveLength(1);
  expect(paths).not.toContain(originalSubmission);
  expect(paths.filter((p) => p === proposalPath)).toHaveLength(1);
  expect(w.text()).toContain('原申请未改动');
  expect(w.findComponent(Editor).exists()).toBe(false);
  // The preserved proposal remains readable as the original submission, not an editable successor.
  await click(w, '查看版本 7');
  expect(action(w, '已提交，看办理单')).toBeDefined();
  expect(w.findAll('a').some((a) => a.attributes('href') === `#/workspace/requests/${source.id}`)).toBe(true);
});

it('ignores stale facts and unfinished choices after refresh; explicit restart writes only a new turn', async () => {
  const stale = { ...discarded, active_successor: anchor, current_revision: 7 };
  const { w, api, setDetail } = mountConversation(stale, (p, init) => {
    if (p !== `${root}/${sid}/turns`) return;
    const body = JSON.parse(String(init?.body));
    const fresh = { ...oldTurn, turn_key: body.turn_key, version: 7, facts: {},
      revision_draft: { parent_id: source.id, item_id: 'ci', purpose: 'new-purpose', target_quantity: 4 } };
    setDetail({ ...discarded, version: 7, turns: [...discarded.turns, fresh], active_turns: [oldTurn, fresh],
      active_successor: { ...anchor, draft_turn_key: body.turn_key, draft_version: 7, correction_id: null } });
    return { version: 7 };
  });
  await flushPromises();
  expect(w.findComponent(Editor).exists()).toBe(false);
  expect(action(w, '接着办剩余部分')).toBeUndefined();
  expect(action(w, '放弃本会话修订草稿')).toBeUndefined();
  const section = w.get('[aria-label="会话修订管理"]');
  const link = section.get('a');
  expect(link.attributes('href')).toBe(`#/workspace/requests/${source.id}`);
  await link.trigger('click');
  expect(api.mock.calls.filter(([, init]) => init?.method)).toEqual([]);
  await section.get('input').setValue('4');
  await section.get('form').trigger('submit');
  await flushPromises();
  const writes = api.mock.calls.filter(([, init]) => init?.method);
  expect(writes.map(([p]) => p)).toEqual([`${root}/${sid}/turns`]);
  expect(JSON.parse(String(writes[0][1]?.body))).toEqual({ turn_key: expect.any(String), expected_version: 6, content: '改成 4 席' });
  expect(w.findComponent(Editor).props('revisionDraft')).toEqual({ parent_id: source.id, item_id: 'ci', purpose: 'new-purpose', target_quantity: 4 });
});

it.each([true, false])('recovers the exact workspace submit before discard, without deleting its attempt (committed: %s)', async (committed) => {
  const { revision_of, payment_proof, correction_id, ...demand } = oldDraft;
  const originalAttempt = { key: cid, body: { expected_version: 2, draft: { ...demand, budget_cents: null,
    assignment_intent: 'buy_then_assign' }, quote: 'original-quote', expected_total_cents: 1000, exception_reason: null } };
  sessionStorage.setItem(slot, JSON.stringify(originalAttempt));
  const { w, api } = mountConversation(view, (p) => {
    if (p !== `${workspace}/submit/lookup`) return;
    if (!committed) throw error(404, 'assistant_procurement_workspace_submit_not_committed');
    return { request_ref: formal };
  });
  await flushPromises();
  await click(w);
  expect(api.mock.calls.filter(([, init]) => init?.method)).toEqual([[`${workspace}/submit/lookup`, {
    method: 'POST', body: JSON.stringify(originalAttempt.body), headers: { 'Idempotency-Key': cid },
  }]]);
  expect(sessionStorage.getItem(slot)).toBe(JSON.stringify(originalAttempt));
  expect(w.text()).toContain(committed ? '已查到原提交' : '尚未查到原提交');
  expect(action(w, '去采购工作台核对原提交')).toBeDefined();
});

it.each([true, false])('checks the saved confirmation key; a submitted conflict shows only an authorized result (readable: %s)', async (readable) => {
  const initial = { ...view, current_revision: 7, active_successor: { ...anchor, proposal_revision: 7 } };
  const { w, api, setDetail } = mountConversation(initial, (p) => {
    if (p === `${root}/${sid}/submissions/${cid}`) throw error(404, 'assistant_submission_not_committed');
    if (p === operation) {
      setDetail({ ...view, active_successor: null });
      throw error(409, 'assistant_successor_already_submitted', readable ? { request_ref: formal } : undefined);
    }
  });
  await flushPromises();
  await click(w);
  const paths = api.mock.calls.map(([p]) => p);
  expect(paths.indexOf(`${root}/${sid}/submissions/${cid}`)).toBeLessThan(paths.indexOf(operation));
  const management = w.get('[aria-label="会话修订管理"]');
  expect(management.text()).toContain('该修订已正式办理');
  expect(management.findAll('a').filter((a) => a.text() === '查看已办理的申请').map((a) => a.attributes('href')))
    .toEqual(readable ? [`#/workspace/requests/${formal.id}`] : []);
});

it('does not let a delayed lookup discard or navigate after the conversation changes', async () => {
  let finish!: (value: any) => void;
  const lookup = new Promise((resolve) => { finish = resolve; });
  const initial = { ...view, current_revision: 7, active_successor: { ...anchor, proposal_revision: 7 } };
  const { w, api } = mountConversation(initial, (p) => p === `${root}/${sid}/submissions/${cid}` ? lookup : undefined);
  await flushPromises();
  await click(w);
  expect(api.mock.calls.some(([p]) => p === `${root}/${sid}/submissions/${cid}`)).toBe(true);
  await w.setProps({ conversationId: nextSid });
  finish({ request_ref: formal });
  await flushPromises();
  expect(w.get('form.conv-foot').attributes('data-conversation-id')).toBe(nextSid);
  expect(w.text()).not.toContain('已查到原提交');
  expect(api.mock.calls.some(([p]) => p === operation)).toBe(false);
});

it('does not discard or let a follow-up replace the confirmation while submit recovery is unavailable', async () => {
  const initial = { ...view, current_revision: 7, active_successor: { ...anchor, proposal_revision: 7 } };
  const { w, api } = mountConversation(initial, (p) => {
    if (p === `${root}/${sid}/submissions/${cid}`) throw error(503, 'unavailable');
  });
  await flushPromises();
  await click(w);
  await w.get('form.conv-foot textarea').setValue('原单进度？');
  await w.get('form.conv-foot').trigger('submit');
  expect(w.findComponent(Editor).props('busy')).toBe(true);
  expect(api.mock.calls.filter(([, init]) => init?.method)).toEqual([]);
  await click(w);
  expect(api.mock.calls.filter(([p]) => p === `${root}/${sid}/submissions/${cid}`)).toHaveLength(2);
});

it('keeps the editor closed if the immediate reload is older than the discard receipt', async () => {
  const { w, setDetail } = mountConversation(view, (p) => {
    if (p === operation) return { turn_key: anchorKey, version: 6, current_revision: 7, event_cursor: 9, replayed: false };
  });
  await flushPromises();
  await click(w);
  expect(w.findComponent(Editor).exists()).toBe(false);
  expect(action(w, '重新起草修订')!.attributes('disabled')).toBeDefined();
  expect(w.text()).toContain('尚未读取到最新会话');
  setDetail({ ...discarded, current_revision: 7 });
  await click(w, '重新读取');
  expect(w.findComponent(Editor).exists()).toBe(false);
});

it('opens the linked workspace on original details without resuming an injected correction', async () => {
  const api = vi.fn(async (p: string) => {
    if (p === workspace) return { version: 6, draft: null, request_ref: source };
    if (p === `/v1/approval-requests/${source.id}`) return original;
    if (p.endsWith('/capabilities')) return { can_create: true };
    if (p.endsWith('/threshold')) return { threshold_cents: 5000 };
    return { items: [] };
  });
  const w = mount(Workspace, { props: { api, identity, conversationId: sid,
    correction: { business_type: 'procurement', source_id: 'stale-source', id: 'old-correction' }, initialPurpose: 'old-purpose' } });
  toUnmount.push(w);
  await flushPromises();
  expect(w.get('[aria-label="对话采购草稿"]').text()).toContain(source.id);
  expect(w.text()).not.toContain('old-purpose');
  expect(api.mock.calls.some(([p]) => p.endsWith('/stale-source'))).toBe(false);
  expect(action(w, '获取可信报价')).toBeUndefined();
  expect(action(w, '修改并重新报价')).toBeUndefined();
  await click(w, '返回原会话');
  expect(w.emitted('returnToConversation')).toEqual([[sid]]);
});
