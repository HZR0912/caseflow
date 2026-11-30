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

it('asks for a concrete demand after browsing when the user requests a formal quote instead of a directory price', async () => {
  const question = '有哪些软件可以采购？';
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return {items: [], assistant_model: {available: false}};
    if (path !== '/v1/assistant/inquiries') throw Error('unexpected write ' + path);
    return {topic: 'directory_price', status: 'found', next_action: 'none', items: [
      {item: {item_id: 'ci-seat', name: '持续集成席位'}, quantity: 1, unit_price_cents: 5500, estimate_cents: 5500, currency: 'CNY'},
      {item: {item_id: 'code-seat', name: '代码托管席位'}, quantity: 1, unit_price_cents: 2500, estimate_cents: 2500, currency: 'CNY'},
    ]};
  });
  const page = mount(Assistant, {props: {api, capabilities: capabilityFixture({businesses: employeeBusinesses})}});
  try {
    await flushPromises();
    await page.get('textarea').setValue(question);
    await page.get('form').trigger('submit');
    await flushPromises();
    const callsAfterBrowse = api.mock.calls.length;
    await page.get('textarea').setValue('不要目录价，请给我正式报价。');
    await page.get('form').trigger('submit');
    await flushPromises();
    expect(api.mock.calls.slice(callsAfterBrowse).map(([path]) => path)).toEqual([]);
    expect(page.text()).toContain('请先选择商品并明确数量');
    expect(page.get('[aria-label="采购咨询记录"]').text()).toContain(question);
    expect(page.findAll('[aria-pressed="true"]')).toHaveLength(0);
    expect(page.emitted('select')).toBeUndefined();
  } finally { page.unmount(); }
});

it('guides a formal quote request on the first turn without opening a business conversation', async () => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (init?.method) throw Error('unexpected write ' + path);
    return {items: [], assistant_model: {available: true}};
  });
  const page = mount(Assistant, {props: {api, capabilities: capabilityFixture({businesses: employeeBusinesses})}});
  try {
    await flushPromises();
    const callsBeforeQuote = api.mock.calls.length;
    await page.get('textarea').setValue('请为当前草稿取得正式报价，先别提交。');
    await page.get('form').trigger('submit');
    await flushPromises();
    expect(api.mock.calls.slice(callsBeforeQuote)).toEqual([]);
    expect(page.text()).toContain('请先选择商品并明确数量');
    expect(page.text()).toContain('本轮未取报价或提交申请');
    expect(page.emitted('select')).toBeUndefined();

    await page.findAll('button').find(button => button.text() === '新建办理会话')!.trigger('click');
    await flushPromises();
    expect(api.mock.calls.slice(callsBeforeQuote)).toEqual([]);
  } finally { page.unmount(); }
});

it('keeps the chosen item for directory lookup and opens a draft only after the user states a purchase demand', async () => {
  const root = '/v1/assistant/conversations';
  const intake = '/v1/assistant/procurement-intake';
  const inquiry = '/v1/assistant/inquiries';
  const browse = '有哪些软件可以采购？';
  const directory = '只看目录价，不用正式报价。';
  const demand = '申请采购两席';
  const ci = {item: {item_id: 'ci-seat', name: '持续集成席位'}, quantity: 1, unit_price_cents: 5500, estimate_cents: 5500, currency: 'CNY'};
  const code = {item: {item_id: 'code-seat', name: '代码托管席位'}, quantity: 1, unit_price_cents: 2500, estimate_cents: 2500, currency: 'CNY'};
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return {items: [], assistant_model: {available: false}};
    if (path === inquiry) return {topic: 'directory_price', status: 'found', next_action: 'none',
      ...(JSON.parse(String(init.body)).text === browse ? {items: [ci, code]} : code)};
    if (path === intake) return {status: 'ready', requirement: {item_id: 'code-seat', quantity: 2}};
    if (path === root) return {id: 'case', version: 0};
    if (path === root + '/case/turns') return {version: 1};
    throw Error('unexpected write ' + path);
  });
  const page = mount(Assistant, {props: {api, capabilities: capabilityFixture({businesses: employeeBusinesses})}});
  const send = async (text: string) => {
    await page.get('textarea').setValue(text);
    await page.get('form').trigger('submit');
    await flushPromises();
  };
  const posts = () => api.mock.calls.filter(([, init]) => init?.method === 'POST');
  try {
    await flushPromises();
    await send(browse);
    const choice = page.findAll('button').find(b => b.text() === '选择代码托管席位')!;
    await choice.trigger('click');
    await send('请给我一份供应商的正式报价。');
    expect(posts().map(([path]) => path)).toEqual([inquiry]);
    expect(choice.attributes('aria-pressed')).toBe('true');
    expect(page.text()).toContain('当前目录已选 code-seat');
    expect(page.emitted('select')).toBeUndefined();

    await send(directory);
    expect(posts().map(([path]) => path)).toEqual([inquiry, inquiry]);
    expect(JSON.parse(String(posts()[1][1]?.body))).toEqual({topic: 'directory_price', text: directory, item_id: 'code-seat'});
    expect(page.get('[aria-label="采购咨询记录"]').text()).toContain('代码托管席位（code-seat）目录单价');
    expect(page.emitted('select')).toBeUndefined();

    await send(demand);
    const writes = posts();
    const input = {content: demand, context: ['code-seat']};
    expect(writes.map(([path]) => path)).toEqual([inquiry, inquiry, intake, root, root + '/case/turns']);
    expect(JSON.parse(String(writes[2][1]?.body))).toEqual(input);
    expect(JSON.parse(String(writes[3][1]?.body))).toEqual({business_type: 'procurement', procurement_intake: input});
    expect(JSON.parse(String(writes[4][1]?.body))).toMatchObject({content: demand, facts: {procurement_item_id: 'code-seat'}});
    expect(page.emitted('select')).toEqual([['case']]);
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

it('keeps the inquiry and hands the exact exploratory draft request to procurement intake without a forced single SKU', async () => {
  const question = '代码托管席位一席多少钱？';
  const draft = '请准备一份采购草稿：一席代码托管和一席持续集成，给我同部门的一位同事，用于维护项目代码和自动构建。两项合计不能超过 1400 元，我先核对。';
  const root = '/v1/assistant/conversations';
  const intake = '/v1/assistant/procurement-intake';
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return {items: [], assistant_model: {available: true}};
    if (path.endsWith('/inquiries')) return {topic: 'directory_price', status: 'found', item: {item_id: 'code-seat', name: '代码托管席位'}, quantity: 1, unit_price_cents: 120000, estimate_cents: 120000};
    if (path === intake) return {status: 'ready', requirement: {item_id: 'code-seat', lines: [{item_id: 'code-seat', quantity: 1}, {item_id: 'ci-seat', quantity: 1}], budget_cents: 140000}};
    if (path === root) return {id: 'case', version: 0};
    if (path === root + '/case/turns') return {version: 1};
    throw Error('unexpected write ' + path);
  });
  const page = mount(Assistant, {props: {api, capabilities: capabilityFixture({businesses: employeeBusinesses})}});
  try {
    await flushPromises();
    for (const text of [question, draft]) {
      await page.get('textarea').setValue(text);
      await page.get('form').trigger('submit');
      await flushPromises();
    }
    const writes = api.mock.calls.filter(([, init]) => init?.method === 'POST');
    expect(writes.map(([path]) => path)).toEqual(['/v1/assistant/inquiries', intake, root, root + '/case/turns']);
    const body = (i: number) => JSON.parse(String(writes[i][1]?.body));
    expect(body(1)).toEqual({content: draft, context: []});
    expect(body(2)).toEqual({business_type: 'procurement', procurement_intake: body(1)});
    expect(body(3)).toMatchObject({content: draft, expected_version: 0});
    expect(body(3).facts).toBeUndefined();
    expect(page.get('[aria-label="采购咨询记录"]').text()).toContain(question);
    expect(page.emitted('select')).toEqual([['case']]);
  } finally { page.unmount(); }
});

it('keeps browse and comparison replies while switching the reference only to a single selected product', async () => {
  const price = (item_id: string, name: string, unit_price_cents: number, quantity = 1) => ({
    item: {item_id, name}, quantity, unit_price_cents, estimate_cents: unit_price_cents * quantity, currency: 'CNY',
  });
  const ci = price('ci-seat', '持续集成席位', 5500);
  const repo = price('repo-seat', '代码托管席位', 2500);
  const requests: unknown[] = [];
  const results = [{items: [ci, repo]}, {...ci}, {...repo}, {...price('repo-seat', '代码托管席位', 2500, 2)}, {items: [ci, repo]}];
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return {items: [], assistant_model: {available: false}};
    if (path !== '/v1/assistant/inquiries') throw Error('unexpected write ' + path);
    requests.push(JSON.parse(String(init.body)));
    return {topic: 'directory_price', status: 'found', next_action: 'none', ...results[requests.length - 1]};
  });
  const page = mount(Assistant, {props: {api, capabilities: capabilityFixture({businesses: employeeBusinesses})}});
  try {
    await flushPromises();
    const questions = ['有哪些软件可以采购？', 'ci-seat 多少钱？', '换成代码托管席位呢？', '两席呢', 'ci-seat 和 repo-seat 哪个便宜？'];
    for (const question of questions) {
      await page.get('textarea').setValue(question);
      await page.get('form').trigger('submit');
      await flushPromises();
    }
    expect(requests).toEqual(questions.map((text, index) => ({topic: 'directory_price', text,
      ...(index >= 2 ? {item_id: index === 2 ? 'ci-seat' : 'repo-seat'} : {}),
    })));
    const chat = page.get('[aria-label="采购咨询记录"]');
    for (const question of questions) expect(chat.text()).toContain(question);
    expect(chat.text()).toContain('¥55.00');
    expect(chat.text()).toContain('¥50.00');
    const start = () => page.findAll('button').find(b => b.text() === '开始办理采购')!;
    expect(start().attributes('disabled')).toBeDefined();
    await page.findAll('button').find(b => b.text() === '选择代码托管席位')!.trigger('click');
    expect(start().attributes('disabled')).toBeUndefined();
    expect(page.emitted('select')).toBeUndefined();
  } finally { page.unmount(); }
});
