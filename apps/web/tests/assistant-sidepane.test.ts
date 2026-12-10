import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

const root = '/v1/assistant/conversations';
const sid = 'case';
const openDraft = '[data-testid="assistant-open-draft"]';
const pane = '.assistant-pane';
const businessFields = 'input, select, details.form-fallback';
const mounts: (() => void)[] = [];
afterEach(() => { while (mounts.length) mounts.pop()!(); });

async function openPage(type?: string, { proposal = false, self = false, empty = false, withdrawn = false } = {}) {
  let revisionDraft: any;
  let runOverride: any;
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (init?.method) {
      if (path.endsWith('/inquiries')) return {
        topic: 'directory_price', status: 'found', item: { item_id: 'ci-seat', name: 'CI' },
        quantity: 2, unit_price_cents: 5500, estimate_cents: 11000,
      };
      throw new Error(`Unexpected write ${path}`);
    }
    if (path === root || path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path === `${root}/${sid}`) return {
      id: sid, version: 1, business_type: type, expires_at: '2099-01-01T00:00:00Z',
      requirement_state: withdrawn ? {intent: 'withdrawn'} : undefined,
      turns: empty ? [] : [{ version: 1, turn_key: 't', content: '准备团队资源', revision_draft: revisionDraft }], submissions: [],
      latest_run: self || runOverride ? { turn_key: 't' } : null,
      current_revision: proposal ? 1 : null, proposals: proposal ? [{ revision: 1 }] : [],
    };
    if (path.endsWith('/runs/t')) return {
      status: 'completed', source_version: 1, turn_key: 't', mode: 'test_model',
      usage: { model_calls: 1, tool_calls: 0 },
      result: self ? {
        decision: { procurement_draft: { purpose: '构建验证', quantity: 1, item_ids: ['ci-seat'], assignee_ids: ['emp'] } },
        explanation: { self_reference: true },
      } : null,
      ...runOverride,
    };
    if (path.endsWith('/proposals/1')) return {
      revision: 1, available: true, request: {}, preview: {}, proposal_digest: 'formal-proposal',
      expires_at: '2099-01-01T00:00:00Z', changed_fields: [],
    };
    if (path.endsWith('/procurement-options')) return {
      self_id: 'emp', people: [{ id: 'emp', display_name: '员工', department_id: 'front' }],
      catalog: [{ item_id: 'ci-seat', name: 'CI' }], licenses: [], requests: [],
    };
    if (path.endsWith('/onboarding-options')) return {
      suggested_person_ids: [], people: [], corrections: [], interpretation: { proposed: {}, server_date: '2026-11-18' },
    };
    if (path.endsWith('/onboarding-batch')) return null;
    if (path.endsWith('/procurement-workspace')) return {version: 1, draft: null};
    if (path.endsWith('/procurement/catalog')) return { items: [] };
    throw new Error(`Unexpected read ${path}`);
  });
  const page = mount(Assistant, {
    attachTo: document.body,
    props: { api, conversationId: type ? sid : undefined, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
  });
  mounts.push(() => page.unmount());
  await flushPromises();
  const button = (scope: string, label: string) => page.get(scope).findAll('button').find(b => b.text() === label)!;
  return {
    page, api, button,
    async reload({ revision, run, pause }: { revision?: any; run?: any; pause?: boolean } = {}) {
      if (pause) withdrawn = true;
      revisionDraft = revision;
      runOverride = run;
      await button('.assistant-conv', '重新读取').trigger('click');
      await flushPromises();
    },
  };
}

it('removes a withdrawn procurement editor on readback and on reopening the conversation', async () => {
  const {page, reload, api} = await openPage('procurement');
  await page.get(openDraft).trigger('click');
  expect(page.get(pane).text()).toContain('采购草稿 · 未提交');
  await reload({pause: true});
  const reopened = await openPage('procurement', {withdrawn: true});
  for (const view of [page, reopened.page]) {
    expect(view.find(pane).exists()).toBe(false);
    expect(view.find(openDraft).exists()).toBe(false);
  }
  expect([...api.mock.calls, ...reopened.api.mock.calls].some(([,init]) => init?.method)).toBe(false);
});

it('起始页和纯询价都不打开右栏，也不创建会话', async () => {
  const { page, api } = await openPage();
  expect(page.find(pane).exists()).toBe(false);
  await page.get('textarea').setValue('ci-seat 两席多少钱');
  await page.get('form').trigger('submit');
  await flushPromises();
  expect(page.text()).toContain('110.00');
  expect(page.find(pane).exists()).toBe(false);
  expect(api.mock.calls.filter(([, init]) => init?.method).map(([path]) => path)).toEqual(['/v1/assistant/inquiries']);
});

it('空会话没有草稿或正式方案时不占用右栏', async () => {
  const { page } = await openPage('onboarding', { empty: true });
  expect(page.find(pane).exists()).toBe(false);
});

it.each([
  ['procurement', '采购', '采购方案编辑'], ['onboarding', '入职', '入职方案编辑'],
  ['offboarding', '离职', '人员方案编辑'], ['role_change', '转岗', '人员方案编辑'],
])('%s 把表单控件留在右栏', async (type, label, editor) => {
  const { page } = await openPage(type);
  expect(page.get('.assistant-conv .turn.step').findAll(businessFields)).toHaveLength(0);
  expect(page.find(pane).exists()).toBe(false);
  await page.get(openDraft).trigger('click');
  expect(page.get(pane).text()).toContain(`${label}草稿 · 未提交`);
  expect(page.get(`${pane} [aria-label="${editor}"]`).findAll('input, select').length).toBeGreaterThan(0);
  expect(page.get('.assistant-conv .turn.step').findAll(businessFields)).toHaveLength(0);
});

it('采购聊天选项显式选择本人，并立即同步右栏与建议句子', async () => {
  const { page, api, button } = await openPage('procurement', { self: true });
  const assignee = page.get<HTMLSelectElement>(`${pane} select[aria-label="确认使用人"]`);
  expect(Array.from(assignee.element.selectedOptions)).toHaveLength(0);
  expect(page.get('.assistant-conv [data-ask-type="person"]').text()).toContain('这一席给谁用？');
  expect(button('.assistant-conv', '按此建议生成办理单')).toBeUndefined();
  await button('.assistant-conv', 'emp (front)').trigger('click');
  expect(Array.from(assignee.element.selectedOptions, option => option.value)).toEqual(['emp']);
  expect(page.get('[data-testid="procurement-sentence"]').text()).toContain('员工');
  expect(button('.assistant-conv', '按此建议生成办理单')).toBeDefined();
  expect(api.mock.calls.some(([, init]) => init?.method)).toBe(false);
});

it('正式方案和草稿互斥，切换及收起保留输入并恢复聊天焦点', async () => {
  const { page, api, button } = await openPage('offboarding', { proposal: true });
  expect(page.get(pane).text()).toContain('办理单（方案版本 1）');
  expect(page.get(pane).find('input').exists()).toBe(false);
  await button(pane, '修改草稿').trigger('click');
  expect(page.find('[aria-label="方案区"]').exists()).toBe(false);
  await page.get(`${pane} input`).setValue('unsaved-person');
  await button(pane, '返回当前方案').trigger('click');
  expect(page.get(pane).find('input').exists()).toBe(false);
  await button(pane, '修改草稿').trigger('click');
  expect(page.get<HTMLInputElement>(`${pane} input`).element.value).toBe('unsaved-person');
  await button(pane, '收起').trigger('click');
  expect(page.find(pane).exists()).toBe(false);
  const entry = page.get<HTMLButtonElement>(openDraft);
  await entry.trigger('click');
  expect(page.get<HTMLInputElement>(`${pane} input`).element.value).toBe('unsaved-person');
  await button(pane, '收起').trigger('click');
  await flushPromises();
  expect(document.activeElement).toBe(entry.element);
  expect(api.mock.calls.some(([, init]) => init?.method)).toBe(false);
});

it('已有采购办理单时，新修订会打开预填的草稿', async () => {
  const { page, reload } = await openPage('procurement', { proposal: true });
  expect(page.find('[aria-label="方案区"]').exists()).toBe(true);
  await reload({ revision: { parent_id: 'original', item_id: 'ci-seat', purpose: '扩容', target_quantity: 4 } });
  expect(page.find('[aria-label="方案区"]').exists()).toBe(false);
  expect(page.get<HTMLInputElement>(`${pane} .draft-fields input[type="number"]`).element.value).toBe('4');
});

it('采购收起后重新读取仍会展开查证失败的草稿', async () => {
  const { page, reload, button } = await openPage('procurement');
  const run = { status: 'waiting', reason: 'model_or_tool_unavailable' };
  await reload({ run });
  expect(page.get(pane).text()).toContain('采购草稿');
  expect(page.text()).toContain('可以换个说法再发一次，或者直接用右侧草稿填写');
  await button(pane, '收起').trigger('click');
  expect(page.find(pane).exists()).toBe(false);
  await reload({ run });
  expect(page.get(pane).text()).toContain('采购草稿');
});

it.each(['offboarding', 'role_change'])('%s 同一轮查证完成或失败时打开草稿', async (type) => {
  const { page, reload, button } = await openPage(type);
  await reload({ run: { status: 'running' } });
  expect(page.find(pane).exists()).toBe(false);
  await reload({ run: { result: { decision: { personnel_draft: {
    operation: type, templates: [], changes: [], evidence: [], request: {
      target_person_id: 'person-1', proposed_effective_at: '2026-12-01T08:00:00Z',
      target_department_id: 'front', target_job_role: 'engineer', suggested_recipients: [],
    },
  } } } } });
  expect(page.get<HTMLInputElement>(`${pane} input`).element.value).toBe('person-1');
  await button(pane, '收起').trigger('click');
  expect(page.find(pane).exists()).toBe(false);
  const failure = { run: { status: 'waiting', reason: 'model_or_tool_unavailable' } };
  await reload(failure);
  expect(page.find(`${pane} input`).exists()).toBe(true);
  await button(pane, '收起').trigger('click');
  await reload(failure);
  expect(page.find(`${pane} input`).exists()).toBe(true);
});

it.each(['procurement', 'onboarding'])('%s 收起再打开保留未保存的用途', async (type) => {
  const { page, api, button } = await openPage(type);
  const input = `${pane} .draft-fields input:not([type])`;
  await page.get(openDraft).trigger('click');
  await page.get(input).setValue('尚未保存的用途');
  await button(pane, '收起').trigger('click');
  expect(page.find(pane).exists()).toBe(false);
  await page.get(openDraft).trigger('click');
  expect(page.get<HTMLInputElement>(input).element.value).toBe('尚未保存的用途');
  expect(api.mock.calls.some(([, init]) => init?.method)).toBe(false);
});

it('keeps the draft editable and retryable without reload when duplicate-purchase exception explanation is required', async () => {
  let version = 1;
  let currentRevision: number | null = null;
  let savedException = '';
  const line = { item_id: 'ci-seat', quantity: 1, assignee_ids: ['emp'], reuse: false };
  const baseRequest = { business_type: 'procurement', purpose: '链路监控联调', lines: [line] };
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      if (path.endsWith('/turns')) {
        expect(body.expected_version).toBe(version);
        const draft = JSON.parse(body.facts.procurement_draft);
        savedException = draft.exception_reason || '';
        version += 1;
        return { version, current_revision: currentRevision };
      }
      if (path.endsWith('/procurement-prepare')) {
        expect(body.expected_version).toBe(version);
        return {
          status: 'ready',
          lines: [],
          request: { ...baseRequest, ...(savedException ? { exception_reason: savedException } : {}) },
        };
      }
      if (path.endsWith('/proposals')) {
        expect(body.expected_version).toBe(version);
        if (!body.request.exception_reason) {
          throw Object.assign(new Error('procurement_lead_exception_explanation_required'), {
            status: 409,
            code: 'procurement_lead_exception_explanation_required',
          });
        }
        currentRevision = 1;
        return { revision: 1 };
      }
      throw new Error(`Unexpected write ${path}`);
    }
    if (path === root || path.endsWith('/events') || path.endsWith('/unfinished')) return { items: [] };
    if (path === `${root}/${sid}`) return {
      id: sid,
      version,
      business_type: 'procurement',
      expires_at: '2099-01-01T00:00:00Z',
      requirement_state: { intent: 'start', purpose: '链路监控联调', lines: [line] },
      turns: [{ version: 1, turn_key: 't1', content: '给 emp 采购一席 ci-seat' }],
      submissions: [],
      latest_run: null,
      current_revision: currentRevision,
      proposals: currentRevision ? [{ revision: currentRevision }] : [],
    };
    if (path.endsWith('/proposals/1')) return {
      revision: 1, available: true, request: { ...baseRequest, exception_reason: savedException },
      preview: {}, proposal_digest: 'dup-ok', expires_at: '2099-01-01T00:00:00Z', changed_fields: [],
    };
    if (path.endsWith('/procurement-options')) return {
      self_id: 'hr',
      department_id: 'front',
      people: [{ id: 'emp', display_name: '员工', department_id: 'front' }],
      catalog: [{ item_id: 'ci-seat', name: 'CI', vendor: 'MockCorp' }],
      licenses: [],
      requests: [],
    };
    if (path.endsWith('/procurement-workspace')) return { version, draft: null };
    if (path.endsWith('/procurement/catalog')) return { items: [] };
    throw new Error(`Unexpected read ${path}`);
  });
  const page = mount(Assistant, {
    attachTo: document.body,
    props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
  });
  mounts.push(() => page.unmount());
  await flushPromises();

  const findBtn = (label: string) => page.findAll('button').find(b => b.text() === label)!;
  await findBtn('按此建议生成办理单').trigger('click');
  await flushPromises();

  expect(page.get('[role="alert"]').text()).toContain('本部门已有同款采购');
  expect(page.find(pane).exists()).toBe(true);
  const exceptionInput = page.findAll(`${pane} label`).find(l => l.text().includes('例外业务说明'))!.get<HTMLInputElement>('input');
  const previewBtn = findBtn('取得报价并预演新方案');
  expect(exceptionInput.attributes('disabled')).toBeUndefined();
  expect(previewBtn.attributes('disabled')).toBeUndefined();

  await exceptionInput.setValue('新增链路监控独立扩容');
  await previewBtn.trigger('click');
  await flushPromises();

  const proposalCalls = api.mock.calls.filter(([path, init]) => init?.method === 'POST' && path.endsWith('/proposals'));
  expect(proposalCalls).toHaveLength(2);
  expect(JSON.parse(String(proposalCalls[1][1]!.body))).toMatchObject({
    expected_version: 3,
    request: { exception_reason: '新增链路监控独立扩容' },
  });
  expect(page.find('[role="alert"]').exists()).toBe(false);
});
