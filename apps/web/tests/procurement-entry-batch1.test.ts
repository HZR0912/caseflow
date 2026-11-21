import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import { capabilityFixture, employeeBusinesses } from './capability-fixture';

it('keeps travel approval questions in the existing general policy search', async () => {
  const api = vi.fn(async (p: string, init?: RequestInit) => {
    if (!init?.method) return {items:[],assistant_model:{available:true}};
    if (p.endsWith('/routing')) return {kind:'policy'};
    if (p.endsWith('/search')) return {items:[]};
    throw Error('unexpected ' + p);
  });
  const page = mount(Assistant, {props:{api,capabilities:capabilityFixture({businesses:employeeBusinesses})}});
  try {
    await flushPromises();
    await page.get('textarea').setValue('差旅报销谁来批？');
    await page.get('form').trigger('submit');
    await flushPromises();
    expect(api.mock.calls.filter(([,i]) => i?.method).map(([p]) => p)).toEqual(['/v1/assistant/routing','/v1/policies/search']);
  } finally {page.unmount();}
});

it('starts a draft for the confirmed item, without inheriting the quantity used for an estimate', async () => {
  const api = vi.fn(async (p: string, init?: RequestInit) => {
    if (!init?.method) return { items: [], assistant_model: { available: false } };
    if (p.endsWith('/inquiries')) return {topic:'directory_price', status:'found', item:{name:'CI',item_id:'ci-seat'}, quantity:2, unit_price_cents:5500, estimate_cents:11000};
    if (p.endsWith('/procurement-intake')) return {status:'ready',requirement:{item_id:'ci-seat'}};
    if (p.endsWith('/conversations')) return {id:'case',version:0};
    if (p.endsWith('/turns')) return {version:1};
    throw Error('unexpected ' + p);
  });
  const page = mount(Assistant, {props:{api,capabilities:capabilityFixture({businesses:employeeBusinesses})}});
  try {
    await flushPromises();
    await page.get('textarea').setValue('ci-seat 两席多少钱');
    await page.get('form').trigger('submit');
    await flushPromises();
    await page.findAll('button').find(b => b.text() === '开始办理采购')!.trigger('click');
    await flushPromises();
    const [_, init] = api.mock.calls.find(([p]) => p.endsWith('/turns'))!;
    const body = JSON.parse(String(init?.body));
    expect(body.content).toBe('开始办理采购');
    expect(body.facts).toEqual({procurement_item_id:'ci-seat'});
  } finally {page.unmount();}
});

it('replays the original draft turn after its save response is lost', async () => {
  const root = '/v1/assistant/conversations', bodies: unknown[] = [];
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return {items: [], assistant_model: {available: false}};
    if (path.endsWith('/procurement-intake')) return { status: 'ready', requirement: { item_id: 'ci-seat' } };
    if (path === root) return { id: 'case', version: bodies.length };
    if (path.endsWith('/turns')) {
      bodies.push(JSON.parse(String(init.body)));
      if (bodies.length === 1) throw Error('响应丢失');
      return { version: 1 };
    }
    throw Error('unexpected ' + path);
  });
  const page = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  try {
    await flushPromises();
    await page.get('textarea').setValue('给我办一席 ci-seat');
    for (let i=0; i<2; i++) { await page.get('form').trigger('submit'); await flushPromises(); }
    expect(bodies).toHaveLength(2);
    expect(bodies[1]).toEqual(bodies[0]);
    expect(page.emitted('select')).toEqual([['case']]);
  } finally { page.unmount(); }
});

it('routes finance-signoff questions to the verified policy and labels the effective threshold', async () => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return { items: [], assistant_model: { available: false } };
    if (path !== '/v1/assistant/inquiries') throw Error('unexpected ' + path);
    expect(JSON.parse(String(init.body)).topic).toBe('policy');
    return {topic: 'policy', status: 'found', items: [], approval_threshold: {threshold_cents: 500000, policy_version: 'example'}};
  });
  const page = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  try {
    await flushPromises();
    await page.get('textarea').setValue('买软件正好五千元，还需要财务签字吗？');
    await page.get('form').trigger('submit');
    await flushPromises();
    expect(page.text()).toContain('当前生效的采购审批门槛：¥5,000.00');
    expect(page.emitted('select')).toBeUndefined();
  } finally { page.unmount(); }
});

it('persists a clarification in order and rechecks the authorized intake before opening a draft', async () => {
  const first = '给我办两三个 ci-seat', last = '两席';
  const root = '/v1/assistant/conversations';
  const pending = { question: '要办几席？' };
  const turns: string[] = [];
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return { items: [], assistant_model: { available: false } };
    const body = JSON.parse(String(init.body));
    if (path.endsWith('/procurement-intake')) return body.content === first
      ? { status: 'clarify', ask: pending } : { status: 'ready', requirement: { item_id: 'ci-seat' } };
    if (path === root) return { id: 'case', version: 0 };
    if (path.endsWith('/turns')) { turns.push(body.content); return { version: turns.length }; }
    throw Error('unexpected ' + path);
  });
  const page = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  try {
    await flushPromises();
    for (const value of [first, last]) {
      await page.get('textarea').setValue(value);
      await page.get('form').trigger('submit');
      await flushPromises();
      if (value === first) { expect(page.text()).toContain(pending.question); expect(turns).toEqual([]); }
    }
    const create = api.mock.calls.find(([p,i]) => p === root && i?.method === 'POST');
    expect(JSON.parse(String(create?.[1]?.body))).toMatchObject({ procurement_intake: { content: last, context: [first] } });
    expect(turns).toEqual([first, last]);
    expect(page.emitted('select')).toEqual([['case']]);
    expect(api.mock.calls.some(([p]) => p.endsWith('/runs'))).toBe(false);
  } finally { page.unmount(); }
});

it('answers a second price question for the same SKU without starting any business', async () => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return { items: [], assistant_model: { available: false } };
    if (path !== '/v1/assistant/inquiries') throw new Error('unexpected write ' + path);
    const body = JSON.parse(String(init.body));
    const quantity = body.item_id === 'ci-seat' ? 2 : 1;
    return { topic: 'directory_price', status: 'found', next_action: 'none',
      item: { item_id: 'ci-seat', name: '持续集成席位' }, quantity,
      unit_price_cents: 5500, estimate_cents: 5500 * quantity, currency: 'CNY' };
  });
  const page = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  try {
    await flushPromises();
    for (const [question, amount] of [['ci-seat一席多少钱？', '¥55.00'], ['那两席呢', '¥110.00']]) {
      await page.get('textarea').setValue(question);
      await page.get('form').trigger('submit');
      await flushPromises();
      expect(page.text()).toContain(amount);
    }
    expect(api.mock.calls.filter(([, i]) => i?.method).map(([p]) => p)).toEqual(Array(2).fill('/v1/assistant/inquiries'));
    expect(page.emitted('select')).toBeUndefined();
  } finally { page.unmount(); }
});

it('does not treat an acknowledgement as procurement consent, including without a model', async () => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/v1/assistant/conversations' && !init?.method)
      return { items: [], assistant_model: { available: false } };
    throw new Error(`Unexpected write or read: ${path}`);
  });
  const page = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  try {
    await flushPromises();
    await page.get('[aria-label="采购咨询或办理"]').setValue('好');
    await page.get('form').trigger('submit');
    await flushPromises();
    expect(page.text()).toContain('请明确要办理的采购需求');
    expect(api.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false);
  } finally { page.unmount(); }
});
