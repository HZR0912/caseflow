import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from '../src/App.vue';
import AssistantConversation from '../src/AssistantConversation.vue';
import { assistantErrorMessage, classifyAssistantError, safeValidationIssues } from '../src/assistantErrors';
import { ApiError } from '../src/session';
import { capabilityFixture } from './capability-fixture';

const root = '/v1/assistant/conversations';
const sid = '00000000-0000-4000-8000-000000000511';
const base = `${root}/${sid}`;
const recovery = { action: 'reload_current_version', current_version: 0 };
const wrappers: ReturnType<typeof mount>[] = [];
afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount());
  vi.unstubAllGlobals();
});

const failure = (status: number, code?: string, version = 0) =>
  new ApiError('private value never shown', status, code, { ...recovery, current_version: version }, version);

describe('按作用域及请求版本恢复', () => {
  const conversation = { scope: 'conversation', expectedVersion: 0 } as const;
  it.each([
    [409, 'assistant_procurement_condition_not_met', 'business'],
    [409, 'assistant_procurement_line_duplicate', 'business'],
    [409, 'assistant_procurement_draft_requirement_changed', 'business'],
    [422, undefined, 'business'],
    [409, 'assistant_version_conflict_reload_required', 'version-conflict'],
    [409, 'assistant_observation_changed_new_proposal_required', 'stale'],
    [409, 'assistant_successor_draft_changed', 'stale'],
    [409, 'procurement_payment_changed', 'stale'],
    [410, 'quote_expired', 'stale'],
    [409, 'assistant_confirmation_digest_mismatch', 'uncertain'],
    [409, 'assistant_operation_key_conflict', 'uncertain'],
    [409, 'assistant_turn_key_payload_mismatch', 'uncertain'],
    [409, 'unknown_internal_code', 'uncertain'],
    [503, 'assistant_procurement_preview_unavailable', 'uncertain'],
    [403, 'assistant_business_scope_revoked', 'private-view'],
  ] as const)('%s %s：%s', (status, code, kind) => {
    const e = failure(status, code);
    const result = classifyAssistantError(e, conversation);
    expect(result.kind).toBe(kind);
    expect(result.requiresReload).toBe(kind === 'version-conflict');
    expect(result.message).not.toMatch(/private value|unknown_internal_code/);
    expect(e.code).toBe(code);
    expect(e.recovery?.current_version).toBe(0);
  });

  it('不把无关的版本字段或已知查回执 404 当会话冲突或权限丢失', () => {
    const newer = failure(409, 'assistant_procurement_condition_not_met', 1);
    expect(classifyAssistantError(newer, conversation).kind).toBe('version-conflict');
    expect(classifyAssistantError(newer, { scope: 'standalone', expectedVersion: 0 }).kind).toBe('business');
    expect(classifyAssistantError(failure(404, 'assistant_submission_not_committed'), { scope: 'lookup' }).kind).toBe('uncertain');
    expect(classifyAssistantError(failure(404, 'assistant_conversation_not_found'), { scope: 'lookup' }).kind).toBe('private-view');
  });
});

it('未知错码、非 JSON 和 FastAPI 校验数组只显示本地中文', async () => {
  expect(assistantErrorMessage('__proto__', 409)).toMatch(/[\u3400-\u9fff]/);
  expect(safeValidationIssues([null, { loc: ['body', 'quantity'], type: 'missing', msg: 'credential123' },
    { loc: ['private-actor42'], type: 'secret_type', input: 'credential123' }])).toEqual([
    { loc: [], msg: '提交内容未通过校验。' }, { loc: [], msg: '席数为必填项。' },
  ]);
  history.replaceState(null, '', '/approvals');
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(new Response('<html>private-actor42</html>', { status: 503 }))
    .mockResolvedValueOnce(Response.json({ detail: 'private-actor42' }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ detail: [{ loc: ['body', 'quantity'], type: 'missing', msg: 'private-actor42' }] }, { status: 422 })));
  const w = mount(App);
  wrappers.push(w);
  await w.get('#credential').setValue('input-credential');
  for (const message of ['服务暂不可用', '暂时无法取得有效结果', '席数为必填项']) {
    await w.get('.login-card').trigger('submit');
    await flushPromises();
    expect(w.get('[role="alert"]').text()).toContain(message);
    expect(w.get('[role="alert"]').text()).not.toMatch(/private-actor42|input-credential|quantity/);
  }
});

function setup(options: {
  turnFailures?: unknown[]; withProposal?: boolean; submitFailure?: unknown;
  proposalRequest?: Record<string, unknown>; proposalPreview?: Record<string, unknown>;
} = {}) {
  let version = 0;
  const turns: any[] = [];
  const turnBodies: any[] = [];
  const confirmationBodies: any[] = [];
  const submitBodies: any[] = [];
  const turnFailures = [...options.turnFailures ?? []];
  const proposal = { revision: 1, proposal_digest: 'digest', available: true, request: options.proposalRequest ?? {},
    preview: { full_plan_preview_ready: false, ...options.proposalPreview }, expires_at: '2099-01-01T00:00:00Z', changed_fields: [] };
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (path === root) return { items: [] };
    if (path === base) return { id: sid, business_type: 'procurement', version, turns, summaries: [], proposals: [], submissions: [],
      requirement_state: {}, current_revision: options.withProposal ? 1 : null,
      restore_targets: [{ target: { initial: true }, version: 0 }, { target: { turn_key: 'previous' }, version: 1 }],
      undo_restore_target: { turn_key: 'previous' } };
    if (path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path.endsWith('/proposals/1')) return { ...proposal };
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (path.endsWith('/turns')) {
      turnBodies.push(body);
      if (turnFailures.length) throw turnFailures.shift();
      const saved = { ...body, version: ++version, procurement_reply: '已回答' };
      turns.push(saved);
      return saved;
    }
    if (path.endsWith('/runs')) return {};
    if (path.endsWith('/confirmations')) {
      confirmationBodies.push(body);
      return { confirmation_id: 'cid' };
    }
    if (path.endsWith('/submissions')) {
      submitBodies.push({ body, key: (init?.headers as Record<string, string>)['Idempotency-Key'] });
      if (submitBodies.length === 1 && options.submitFailure) throw options.submitFailure;
      return { request_ref: { kind: 'approval', id: 'receipt' } };
    }
    if (path.endsWith('/submissions/cid')) throw failure(404, 'assistant_submission_not_committed');
    return {};
  });
  const w = mount(AssistantConversation, { props: { api, conversationId: sid, capabilities: capabilityFixture() }, global: { stubs: { ProcurementAssistant: true } } });
  wrappers.push(w);
  const button = (label: string) => w.findAll('button').find(b => b.text() === label)!;
  const input = (value: string) => w.get('#assistant-input').setValue(value);
  const send = async () => { await w.get('form.conv-foot').trigger('submit'); await flushPromises(); };
  const why = (label: string) => w.get('#' + button(label).attributes('aria-describedby')).text();
  return { w, api, input, send, button, why, turnBodies, confirmationBodies, submitBodies, setVersion: (v: number) => { version = v; } };
}

it.each([
  { assignees: [], request: {}, manifestDepartment: { department_id: 'front' }, expected: '新购 2 席，拟指定 0 席，待分配 2 席' },
  { assignees: ['employee_01'], request: { department_id: 'front' }, manifestDepartment: {}, expected: '新购 2 席，拟指定 1 席（employee_01），待分配 1 席' },
  { assignees: ['employee_01', 'employee_02'], request: {}, manifestDepartment: { department_id: 'front' }, expected: '新购，供应商。使用人 employee_01、employee_02。' },
])('采购方案右栏按实名名单 ($assignees) 展示分配状态、归属部门和可信报价', async ({ assignees, request, manifestDepartment, expected }) => {
  const validUntil = '2099-01-01T00:00:00Z';
  const f = setup({ withProposal: true, proposalRequest: request, proposalPreview: {
    full_plan_preview_ready: true,
    manifest: {
      ...manifestDepartment,
      items: [{ item_id: 'ci-seat', name: '持续集成席位', vendor: '供应商', quantity: 2,
        assignee_ids: assignees, unit_price_cents: 5500, total_cents: 11000, valid_until: validUntil }],
      reused_licenses: [], total_cents: 11000, high_amount: false,
    },
  } });
  await flushPromises();
  const sheet = f.w.get('aside [aria-label="方案区"]');
  expect(sheet.get('.sheet-body').text()).toContain('归属部门：front');
  const row = sheet.get('.items tr.desc').text();
  expect(row).toContain(expected);
  expect(row).toContain('报价有效至 ' + new Date(validUntil).toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' }));
  expect(sheet.get('.items tr.main').findAll('td').map(cell => cell.text())).toEqual(['持续集成席位', '¥55.00', '2', '¥110.00']);
  expect(sheet.get('.items tfoot th').text()).toBe('本次应付');
  expect(sheet.get('.items tfoot td').text()).toBe('¥110.00');
  if (assignees.length === 2) expect(row).not.toContain('待分配');
});

it('版本 0 同版本业务 409 保留输入，改后可立即发送', async () => {
  const f = setup({ turnFailures: [failure(409, 'assistant_procurement_condition_not_met')] });
  await flushPromises();
  expect(f.why('发送并查证')).toContain('输入本轮');
  expect(f.why('保存本轮需求')).toContain('输入本轮');
  expect(f.why('查证本轮需求')).toContain('先保存');
  expect(f.why('还原到指定历史版本')).toContain('先选择');
  await f.input('原条件');
  await f.send();
  expect(f.w.get('[role="alert"]').text()).toContain('采购条件未满足');
  expect(f.button('发送并查证').attributes('disabled')).toBeUndefined();
  expect((f.w.get('#assistant-input').element as HTMLTextAreaElement).value).toBe('原条件');
  await f.input('调整条件');
  await f.send();
  expect(f.turnBodies.map(body => [body.expected_version, body.content])).toEqual([[0, '原条件'], [0, '调整条件']]);
});

it('真冲突锁写，旧读不能解锁；完整重读后可保存', async () => {
  const f = setup({ turnFailures: [failure(409, 'assistant_version_conflict', 2)] });
  await flushPromises();
  await f.input('原文字');
  await f.send();
  expect(f.why('发送并查证')).toContain('重新读取');
  expect(f.why('撤销上次有效编辑')).toContain('重新读取');
  expect(f.why('重置为空草稿')).toContain('重新读取');
  await f.button('重新读取').trigger('click');
  await flushPromises();
  await f.send();
  expect(f.turnBodies).toHaveLength(1);
  f.setVersion(2);
  await f.button('重新读取').trigger('click');
  await flushPromises();
  await f.send();
  expect(f.turnBodies.at(-1)).toMatchObject({ content: '原文字', expected_version: 2 });
});

it.each([failure(409, 'assistant_turn_key_payload_mismatch'), failure(503, 'assistant_procurement_preview_unavailable'), new Error('network leak')])(
  '结果未明不能换键，原输入可按原请求核对', async error => {
    const f = setup({ turnFailures: [error] });
    await flushPromises();
    await f.input('原文字');
    await f.send();
    await f.input('新文字');
    expect(f.why('发送并查证')).toContain('恢复原文字');
    await f.send();
    expect(f.turnBodies).toHaveLength(1);
    await f.input('原文字');
    await f.send();
    expect(f.turnBodies).toHaveLength(2);
    expect(f.turnBodies[1]).toEqual(f.turnBodies[0]);
  },
);

it('确认按钮说明怎样解除未发送文字；提交冲突按原确认先查回执', async () => {
  const f = setup({ withProposal: true, submitFailure: failure(409, 'assistant_submission_key_conflict') });
  await flushPromises();
  await f.input('未加入草稿');
  expect(f.why('确认并提交版本 1')).toContain('先发送或清空输入');
  await f.input('');
  await f.button('确认并提交版本 1').trigger('click');
  await flushPromises();
  expect(f.button('提交或恢复版本 1').attributes('disabled')).toBeDefined();
  await f.button('核对原确认结果').trigger('click');
  await flushPromises();
  expect(f.api.mock.calls.some(([path]) => path === `${base}/submissions/cid`)).toBe(true);
  expect(f.confirmationBodies).toHaveLength(1);
  expect(f.submitBodies).toEqual([{ body: { confirmation_id: 'cid' }, key: 'cid' }, { body: { confirmation_id: 'cid' }, key: 'cid' }]);
});

it('证据失效只禁旧方案，不把新输入锁住', async () => {
  const f = setup({ withProposal: true, submitFailure: failure(409, 'assistant_observation_changed') });
  await flushPromises();
  await f.button('确认并提交版本 1').trigger('click');
  await flushPromises();
  expect(f.w.get('[role="alert"]').text()).toContain('重新查证');
  expect(f.w.find('[aria-label="采购方案确认"]').exists()).toBe(false);
  await f.input('重新查证库存');
  expect(f.button('发送并查证').attributes('disabled')).toBeUndefined();
});
