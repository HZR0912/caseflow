import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import FollowupPanel from '../src/FollowupPanel.vue';
import OnboardingAssistant from '../src/OnboardingAssistant.vue';
import PersonnelPanel from '../src/PersonnelPanel.vue';
import ProcurementPanel from '../src/ProcurementPanel.vue';
import { ApiError } from '../src/session';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';
import personnelProjection from './fixtures/personnel-waiting-hr.json';

const root = '/v1/assistant/conversations';
const sid = 'recovery';
const conversationPath = `${root}/${sid}`;
const workspace = `${conversationPath}/procurement-workspace`;
const followup = `${conversationPath}/followup/approval/original`;
const identity = { id: 'emp', role: 'employee', tenant: 'audit' };
const bad = (status: number, code: string) => new ApiError(code, status, code);
const mounts: VueWrapper[] = [];
const track = <T extends VueWrapper>(w: T) => (mounts.push(w), w);
const button = (w: VueWrapper, label: string) => w.findAll('button').find(b => b.text() === label)!;
const click = async (w: VueWrapper, label: string) => { await button(w, label).trigger('click'); await flushPromises(); };
const body = (init?: RequestInit) => JSON.parse(String(init?.body));
function deferred<T = any>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(r => { resolve = r; });
  return { promise, resolve };
}
afterEach(() => {
  for (const w of mounts.splice(0)) if (w.exists()) w.unmount();
  vi.useRealTimers();
  window.location.hash = '';
  sessionStorage.removeItem('caseflow:p7:attempt:audit:emp');
});

const catalog = [{ item_id: 'ci-seat', name: 'CI', unit_price_cents: 400 }];
const directory = [{ id: 'emp', display_name: '员工', department_id: 'front' }, { id: 'other', display_name: '同事', department_id: 'front' }];
const line = { item_id: 'ci-seat', quantity: 1, assignee_ids: ['emp'], reuse: false };
const draft = { lines: [{ item_id: 'ci-seat', quantity: 1, assignee_ids: ['emp'] }], purpose: 'saved purpose', budget_cents: 9000, assignment_intent: 'buy_then_assign' };
const requestRef = { kind: 'approval', id: 'original' };
const detail = { id: 'original', status: 'awaiting_approval', requester: 'emp' };
const quote = (quantity: number, id: string) => ({ quote: id, quote_id: id, item_id: 'ci-seat', quantity, total_cents: 400 * quantity, valid_until: '2099-01-01T00:00:00Z' });
function workspaceRead(path: string) {
  if (path === '/v1/procurement/capabilities') return { can_create: true };
  if (path === '/v1/procurement/catalog') return { items: catalog };
  if (path === '/v1/procurement/people') return { items: directory, department_id: 'front' };
  if (path === '/v1/procurement/threshold') return { threshold_cents: 500000 };
  if (path.endsWith('/available-licenses') || path.endsWith('/manual-reviews')) return { items: [] };
  throw new Error(`Unexpected workspace read ${path}`);
}

it('releases the revoked workspace generation, without letting an old write unset the new busy lock', async () => {
  vi.useFakeTimers();
  const oldWrite = deferred();
  const nextRead = deferred();
  let revoked = false, holdRefresh = false;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/v1/procurement/quote') return quote(1, 'first');
    if (path === '/v1/procurement/requests') return init?.method === 'POST' ? oldWrite.promise : { items: [detail] };
    if (path === '/v1/approval-requests/original') {
      if (revoked) throw bad(404, 'request_not_found');
      return detail;
    }
    if (holdRefresh && path === '/v1/procurement/capabilities') return nextRead.promise;
    return workspaceRead(path);
  });
  const w = track(mount(ProcurementPanel, { props: { api, identity } }));
  await flushPromises();
  await w.findAll('button').find(b => b.text().startsWith('original ·'))!.trigger('click');
  await flushPromises();
  await w.get('[aria-label="使用人"]').setValue(['emp']);
  await w.get('[aria-label="商品"]').setValue('ci-seat');
  await w.get('[name="purpose"]').setValue('pending');
  await click(w, '获取可信报价');
  await w.get('form').trigger('submit');
  await flushPromises();
  expect(api.mock.calls.some(([p, init]) => p === '/v1/procurement/requests' && init?.method === 'POST')).toBe(true);
  expect(button(w, '刷新').attributes('disabled')).toBeDefined();
  revoked = true;
  await vi.advanceTimersByTimeAsync(3000);
  expect(w.text()).toContain('request_not_found');
  expect(button(w, '刷新').attributes('disabled')).toBeUndefined();
  holdRefresh = true;
  await click(w, '刷新');
  expect(button(w, '刷新').attributes('disabled')).toBeDefined();
  oldWrite.resolve({ ...detail, id: 'late-write' });
  await flushPromises();
  expect(w.text()).not.toContain('late-write');
  expect(button(w, '刷新').attributes('disabled')).toBeDefined();
  nextRead.resolve({ can_create: true });
  await flushPromises();
  expect(button(w, '刷新').attributes('disabled')).toBeUndefined();
});

it('keeps edited saved workspace lines after known quote/submit rejections; unknown submit only replays its original body and key', async () => {
  let quotes = 0, submits = 0, lookups = 0;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === workspace) return { version: 4, draft, request_ref: null };
    if (path === `${workspace}/quote`) {
      if (++quotes === 1) throw bad(409, 'procurement_insufficient_available_seats');
      return quote(body(init).draft.lines[0].quantity, `quote-${quotes}`);
    }
    if (path === `${workspace}/submit`) {
      if (++submits === 1) throw bad(409, 'procurement_lead_exception_explanation_required');
      if (submits === 2) throw bad(503, 'result_unavailable');
      return { version: 5, draft: null, request_ref: requestRef };
    }
    if (path === `${workspace}/submit/lookup`) {
      if (++lookups === 1) throw bad(409, 'assistant_procurement_workspace_submit_key_conflict');
      throw bad(404, 'assistant_procurement_workspace_submit_not_committed');
    }
    if (path === '/v1/procurement/requests') return { items: [] };
    if (path === '/v1/approval-requests/original') return detail;
    return workspaceRead(path);
  });
  const w = track(mount(ProcurementPanel, { props: { api, identity, conversationId: sid } }));
  await flushPromises();
  await w.get('[aria-label="数量"]').setValue(4);
  await w.get('[name="purpose"]').setValue('local purpose');
  await click(w, '获取可信报价');
  expect(w.text()).toContain('procurement_insufficient_available_seats');
  expect(w.get<HTMLInputElement>('[aria-label="数量"]').element.value).toBe('4');
  await w.get('[aria-label="数量"]').setValue(2);
  await click(w, '获取可信报价');
  await w.get('form').trigger('submit'); await flushPromises();
  expect(w.text()).toContain('procurement_lead_exception_explanation_required');
  expect(w.get<HTMLTextAreaElement>('[name="purpose"]').element.value).toBe('local purpose');
  expect(button(w, '确认报价并提交').attributes('disabled')).toBeDefined();
  await w.findAll('label').find(l => l.text().includes('重复采购或团队超额的业务增量说明'))!.get('textarea').setValue('second team');
  await click(w, '获取可信报价');
  expect(submits).toBe(1);
  await w.get('form').trigger('submit'); await flushPromises();
  const attempts = () => api.mock.calls.filter(([p]) => p === `${workspace}/submit`).map(([, init]) => init);
  const lookup = api.mock.calls.find(([p]) => p === `${workspace}/submit/lookup`)![1];
  expect(body(attempts()[1])).toMatchObject({ quote: 'quote-3', exception_reason: 'second team', draft: {purpose: 'local purpose', lines: [{quantity: 2}]} });
  expect(lookup).toEqual(attempts()[1]);
  expect(button(w, '重试原提交')).toBeUndefined();
  await click(w, '刷新并核对');
  expect(api.mock.calls.filter(([p]) => p === `${workspace}/submit/lookup`).map(([, init]) => init)).toEqual([attempts()[1], attempts()[1]]);
  expect(attempts()).toHaveLength(2);
  await click(w, '重试原提交');
  expect(attempts()[2]).toEqual(attempts()[1]);
  expect(w.text()).toContain('原申请编号 original');
});

it('discards a definitively expired personnel confirmation while retaining the business key, then replays an unknown response exactly', async () => {
  let previews = 0, creates = 0;
  let readFailed = false;
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (!init?.method) {
      if (readFailed) throw bad(503, 'personnel_list_unavailable');
      return { items: [] };
    }
    if (path.endsWith('/preview')) return { confirmation: `confirmation-${++previews}`, confirmed_input: body(init) };
    if (++creates === 1) throw bad(409, 'personnel_confirmation_expired_or_changed');
    if (creates === 2) throw new Error('lost response');
    return personnelProjection;
  });
  const w = track(mount(PersonnelPanel, { props: { api, identity, correction: { id: 'corr', business_type: 'offboarding' } } }));
  await flushPromises();
  await w.get('[name="proposed_effective_at"]').setValue('2026-12-09T09:00');
  await w.get('[name="text"]').setValue('retain this reason');
  const submit = async () => { await w.get('form.personnel-form').trigger('submit'); await flushPromises(); };
  await submit(); await submit();
  expect(button(w, '核对申请与办理范围')).toBeDefined();
  expect(w.get<HTMLTextAreaElement>('[name="text"]').element.value).toBe('retain this reason');
  await submit();
  expect(creates).toBe(1);
  await submit();
  readFailed = true;
  await w.get('button[aria-label="刷新"]').trigger('click'); await flushPromises();
  expect(w.text()).toContain('personnel_list_unavailable');
  readFailed = false;
  await submit();
  const writes = api.mock.calls.filter(([p, init]) => p.endsWith('/requests') && init?.method === 'POST').map(([, init]) => init!);
  expect(previews).toBe(2);
  expect(writes.map(init => new Headers(init.headers).get('Personnel-Confirmation'))).toEqual(['confirmation-1', 'confirmation-2', 'confirmation-2']);
  expect(writes.map(init => new Headers(init.headers).get('Correction-Id'))).toEqual(['corr', 'corr', 'corr']);
  expect(new Set(writes.map(init => new Headers(init.headers).get('Idempotency-Key'))).size).toBe(1);
  expect(writes[1]).toEqual(writes[2]);
});

function assistantRead(type: string, overrides: Record<string, any> = {}) {
  return { id: sid, version: 1, business_type: type, expires_at: '2099-01-01T00:00:00Z', turns: [{ version: 1, content: '已明确的业务需求' }], submissions: [], current_revision: null, proposals: [], ...overrides };
}
function mountAssistant(api: (path: string, init?: RequestInit) => Promise<any>) {
  return track(mount(Assistant, { attachTo: document.body, props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } }));
}
const person = { person_id: 'emp', display_name: '员工', department_id: 'front', job_role: 'engineer', employment_start: '2026-12-01', employment_end: '2027-01-01', permission: 'read', ready: true, requested_changes: {}, resources: [] };
const onboardingOptions = { suggested_person_ids: ['emp'], people: [person], corrections: [], interpretation: { proposed: {}, server_date: '2026-12-01' } };
const openDraft = '[data-testid="assistant-open-draft"]';
const onboarding = '核对依据并预演入职方案';

it('onboarding parent reuses the saved turn after quote expiry, and replays an uncertain proposal exactly', async () => {
  let proposals = 0, quotes = 0, version = 1;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === root || path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path === conversationPath) return assistantRead('onboarding', { version });
    if (path.endsWith('/onboarding-options')) return onboardingOptions;
    if (path.endsWith('/onboarding-batch')) return null;
    if (path.endsWith('/catalog')) return { items: catalog };
    if (path.endsWith('/turns')) return { version: ++version };
    if (path.endsWith('/quote')) return quote(1, `q-${++quotes}`);
    if (path.endsWith('/proposals') && init?.method === 'POST') {
      if (++proposals === 1) throw bad(409, 'procurement_quote_changed_or_expired');
      if (proposals === 2) throw new Error('proposal response lost');
      return {};
    }
    throw new Error(`Unexpected onboarding request ${path}`);
  });
  const w = mountAssistant(api);
  await flushPromises(); await w.get(openDraft).trigger('click');
  await w.get('.assistant-pane select[multiple]:nth-of-type(1)').setValue(['emp']);
  await w.findAll('.assistant-pane select[multiple]')[1].setValue(['ci-seat']);
  const exception = () => w.findAll('.assistant-pane label').find(l => l.text().includes('例外业务说明'))!.get('input');
  await exception().setValue('independent exception');
  await click(w, onboarding);
  expect(w.text()).toContain('procurement_quote_changed_or_expired');
  expect(exception().attributes('disabled')).toBeUndefined();
  await click(w, onboarding);
  expect(exception().attributes('disabled')).toBeDefined();
  await click(w, onboarding);
  const writes = api.mock.calls.filter(([p]) => p.endsWith('/proposals')).map(([, init]) => body(init));
  expect(api.mock.calls.filter(([p]) => p.endsWith('/turns'))).toHaveLength(1);
  expect(quotes).toBe(2);
  expect(writes[0].proposal_key).not.toBe(writes[1].proposal_key);
  expect(writes[1]).toEqual(writes[2]);
  expect(writes[1]).toMatchObject({expected_version: 2, request: {procurement: {purpose: '已明确的业务需求', exception_reason: 'independent exception', lines: [{quote: 'q-2'}]}}});
});

it('onboarding rereads a real version conflict and requires explicit review before recording a new turn', async () => {
  const conversation = assistantRead('onboarding');
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith('/onboarding-options')) return onboardingOptions;
    if (path.endsWith('/onboarding-batch')) return null;
    if (path.endsWith('/catalog')) return { items: catalog };
    if (path === conversationPath) return assistantRead('onboarding', { version: 7, turns: [{ content: '并发更新' }] });
    if (path.endsWith('/turns')) return {version: body(init).expected_version + 1};
    if (path.endsWith('/proposals')) {
      if (body(init).expected_version === 2) throw bad(409, 'assistant_version_conflict_reload_required');
      return {};
    }
    throw new Error(`Unexpected onboarding request ${path}`);
  });
  const w = track(mount(OnboardingAssistant, { props: { api, conversation } }));
  await flushPromises(); await click(w, onboarding);
  expect(button(w, onboarding).attributes('disabled')).toBeDefined();
  await click(w, '重新读取入职会话');
  expect(w.text()).toContain('会话版本 7：并发更新');
  expect(button(w, onboarding).attributes('disabled')).toBeDefined();
  await click(w, '已核对，保留当前填写内容');
  await click(w, onboarding);
  expect(api.mock.calls.filter(([p]) => p.endsWith('/turns')).map(([, init]) => body(init).expected_version)).toEqual([1, 7]);
});

it.each(['batch', 'paid'] as const)('onboarding keeps %s procurement attached to its original scope', async kind => {
  const isBatch = kind === 'batch';
  const paid = { item_id: 'ci-seat', paid: true };
  const correction = { id: 'corr', source_id: 'prior', person_id: 'emp', ready: true, lines: [paid, {item_id: 'repo-seat', paid: false}] };
  const options = { ...onboardingOptions, corrections: isBatch ? [] : [correction] };
  const batch = isBatch ? { root_session_id: 'root', members: [{person_id: 'emp', session_id: sid, requests: []}], item_ids: ['ci-seat'], demand: {requests: [{id: 'bulk-demand'}]} } : null;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith('/onboarding-options')) return options;
    if (path.endsWith('/onboarding-batch')) return batch;
    if (path.endsWith('/catalog')) return { items: catalog };
    if (path.endsWith('/turns')) return { version: 2 };
    if (path.endsWith('/quote')) return { quote: `quote-${body(init).item_id}`, total_cents: 200 };
    if (path.endsWith('/proposals')) return {};
    throw new Error(`Unexpected request ${path}`);
  });
  const w = track(mount(OnboardingAssistant, { props: { api, conversation: assistantRead('onboarding'), initialCorrectionId: isBatch ? undefined : 'corr' } }));
  await flushPromises();
  await click(w, onboarding);
  const procurement = body(api.mock.calls.find(([p]) => p.endsWith('/proposals'))?.[1]).request.procurement;
  const quoted = api.mock.calls.filter(([p]) => p.endsWith('/quote')).map(([, init]) => body(init).item_id);
  if (isBatch) {
    expect(procurement).toEqual({demand_request_id: 'bulk-demand'});
    expect(quoted).toEqual([]);
    expect(w.text()).not.toContain('例外业务说明');
  } else {
    expect(procurement.lines).toEqual([{item_id: 'ci-seat', quantity: 1}, {item_id: 'repo-seat', quantity: 1, quote: 'quote-repo-seat'}]);
    expect(quoted).toEqual(['repo-seat']);
  }
});

it('procurement parent keeps a correctable expired quote local, reuses an unchanged saved turn and only writes a new turn for changed quantity', async () => {
  let version = 1, proposals = 0, prepares = 0;
  let saved = { lines: [line], purpose: 'audit purpose' };
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === root || path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path === conversationPath) return assistantRead('procurement', { version, requirement_state: {intent: 'start', ...saved} });
    if (path.endsWith('/procurement-options')) return { self_id: 'emp', people: directory, catalog, licenses: [], requests: [] };
    if (path === workspace) return { version, draft: null };
    if (path.endsWith('/turns')) {
      expect(body(init).expected_version).toBe(version);
      saved = JSON.parse(body(init).facts.procurement_draft);
      return { version: ++version };
    }
    if (path.endsWith('/procurement-prepare')) {
      expect(body(init).expected_version).toBe(version);
      return { status: 'ready', lines: [], request: { ...saved, quote: `distinct-${++prepares}` } };
    }
    if (path.endsWith('/proposals')) {
      if (++proposals <= 2) throw bad(409, 'procurement_quote_changed_or_expired');
      if (proposals === 3) throw bad(503, 'result_unavailable');
      return {};
    }
    throw new Error(`Unexpected procurement request ${path}`);
  });
  const w = mountAssistant(api);
  await flushPromises(); await w.get(openDraft).trigger('click');
  const prepare = '取得报价并预演新方案';
  await click(w, prepare);
  expect(w.text()).toContain('正式报价已变化或过期，请重新取价并预演。');
  expect(w.text()).not.toContain('procurement_quote_changed_or_expired');
  expect(button(w, prepare).attributes('disabled')).toBeUndefined();
  await click(w, prepare);
  expect(api.mock.calls.filter(([p]) => p.endsWith('/turns'))).toHaveLength(1);
  await w.get('.assistant-pane input[type=number]').setValue(2);
  await w.get('.assistant-pane select[aria-label="确认使用人"]').setValue(['emp', 'other']);
  // Leave no seats unassigned when increasing quantity.
  expect(api.mock.calls.filter(([p]) => p === conversationPath)).toHaveLength(1);
  await click(w, prepare);
  expect(api.mock.calls.filter(([p]) => p.endsWith('/turns'))).toHaveLength(2);
  expect(proposals).toBe(3);
  await click(w, '按原键重试');
  const writes = api.mock.calls.filter(([p]) => p.endsWith('/proposals')).map(([, init]) => body(init));
  expect(writes[0].proposal_key).not.toBe(writes[1].proposal_key);
  expect(writes[2]).toEqual(writes[3]);
});

it('assistant followup disowns old actions on resync and restarts exactly one poll after manual recovery', async () => {
  vi.useFakeTimers();
  const first = deferred(), second = deferred();
  let reads = 0, actions = 0;
  const openRequest = {id: 'open_request', label: '进入原办理流程核对', requires_confirmation: false};
  const originalHref = `#/workspace/requests/${requestRef.id}`;
  const feed = { events: [], cursor: 'opaque', has_more: false, fact_version: 'v1', facts: {
    progress: {label: '当前授权记录'}, business: {}, corrections: [], plan_version: 'v1',
    allowed_actions: [openRequest],
  }, actions: [{...openRequest, token: 'action-token'}] };
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === root || path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path === conversationPath) return assistantRead('procurement', { submissions: [{ business_key: 'key', request_ref: requestRef }] });
    if (path.endsWith('/procurement-options')) return { people: [], catalog, licenses: [], requests: [] };
    if (path === workspace) return { version: 1, draft: null };
    if (path.startsWith(followup)) {
      if (init?.method) return ++actions === 1 ? first.promise : second.promise;
      ++reads;
      if (reads === 2) throw bad(409, 'assistant_followup_resync_required');
      if (reads === 4 || reads === 5) throw bad(403, 'denied');
      return feed;
    }
    throw new Error(`Unexpected followup request ${path}`);
  });
  const w = mountAssistant(api);
  await flushPromises();
  const panel = w.findComponent(FollowupPanel);
  await click(panel, openRequest.label);
  await vi.advanceTimersByTimeAsync(3000);
  expect(panel.text()).toContain('重新同步');
  expect(button(panel, openRequest.label)).toBeUndefined();
  await vi.advanceTimersByTimeAsync(3000);
  expect(api.mock.calls.filter(([p, init]) => p.startsWith(followup) && !init?.method).map(([p]) => p)).toEqual([followup, `${followup}?cursor=opaque`, followup]);
  expect(button(panel, openRequest.label).attributes('disabled')).toBeUndefined();
  await click(panel, openRequest.label);
  const hashBeforeAction = window.location.hash;
  const navigation = {href: originalHref, original_flow_required: true, fact_version: feed.fact_version};
  first.resolve(navigation); await flushPromises();
  expect(window.location.hash).toBe(hashBeforeAction);
  expect(button(panel, openRequest.label).attributes('disabled')).toBeDefined();
  second.resolve(navigation); await flushPromises();
  expect(window.location.hash).toBe(originalHref);
  await vi.advanceTimersByTimeAsync(3000);
  expect(panel.text()).toContain('denied');
  expect(panel.text()).not.toContain('当前授权记录');
  await click(panel, '刷新办理进度');
  await vi.advanceTimersByTimeAsync(9000);
  expect(reads).toBe(5);
  await click(panel, '刷新办理进度');
  expect(reads).toBe(6);
  await vi.advanceTimersByTimeAsync(3000);
  expect(reads).toBe(7);
  expect(actions).toBe(2);
  mounts.pop(); w.unmount();
  await vi.advanceTimersByTimeAsync(9000);
  expect(reads).toBe(7);
});
