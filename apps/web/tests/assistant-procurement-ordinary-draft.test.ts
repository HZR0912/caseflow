import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import ProcurementAssistant from '../src/ProcurementAssistant.vue';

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
