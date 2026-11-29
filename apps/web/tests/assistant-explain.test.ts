import { mount, flushPromises } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import { capabilityFixture } from './capability-fixture';

const root = '/v1/assistant/conversations';
const sid = '00000000-0000-4000-8000-000000000001';
const explanation = {kind:'complete',summary:'已有完整建议。',headline:'已核对本轮需求。',facts:['已查到授权资料。'],next:'请核对后生成办理单。'};
function setup(withExplanation: boolean, stale = false) {
  const api = vi.fn(async (path: string) => {
    if (path === root) return {items:[]};
    if (path.endsWith('/events')) return {items:[]};
    if (path.includes('/runs/')) return {turn_key:'t2',status:stale?'stale':'completed',mode:'test_model',provider:'double',model:'script',usage:{model_calls:2,tool_calls:1},result:stale?null:{
      message:'旧结果正文',reason:'model_protocol_invalid',observations:[],
      decision:{candidate:{summary:'旧候选说明',lines:[{item_id:'旧商品'}]},questions:['旧追问']},
      ...(withExplanation?{explanation}:{})}};
    return {id:sid,business_type:'onboarding',version:stale?3:2,
      turns:[{turn_key:'t1',content:'第一轮需求',version:1},{turn_key:'t2',content:'第二轮需求',version:2},...(stale?[{turn_key:'t3',content:'第三轮需求',version:3}]:[])],
      summaries:[{turn_key:'t1',kind:'clarification_required',summary:'此前需要补充说明。'},
                 {turn_key:'t2',kind:'complete',summary:explanation.summary}],
      proposals:[],submissions:[],latest_run:{turn_key:'t2'}};
  });
  return {api,w:mount(Assistant,{props:{api,conversationId:sid,capabilities:capabilityFixture()}})};
}

it('renders the template once and keeps mode, counts and reason in evidence', async () => {
  const {w}=setup(true); await flushPromises();
  const result=w.get('[aria-label="查证结果"]');
  for(const text of [explanation.headline,...explanation.facts,explanation.next,'模型替身验证','查证完成','模型调用 2 次','查询 1 次']) expect(result.text()).toContain(text);
  for(const text of ['旧结果正文','等待原因','旧候选说明','旧商品','旧追问']) expect(result.text()).not.toContain(text);
  expect(result.get('details.basis').text()).toContain('原因代码：model_protocol_invalid');
  w.unmount();
});

it('keeps the legacy result without an explanation', async () => {
  const {w}=setup(false); await flushPromises();
  const result=w.get('[aria-label="查证结果"]');
  for(const text of ['旧结果正文','等待原因','旧候选说明','旧商品','旧追问']) expect(result.text()).toContain(text);
  expect(result.text()).not.toContain(explanation.headline);
  w.unmount();
});

it.each([false,true])('places only prior summaries after their own turn, stale=%s', async stale => {
  const {api,w}=setup(true,stale); await flushPromises();
  const messages=w.findAll('article.turn').map(a=>a.text());
  const index=messages.findIndex(t=>t.includes('第一轮需求'));
  expect(messages[index+1]).toBe('助手此前需要补充说明。');
  expect(w.text()).not.toContain(explanation.summary);
  expect(w.findAll('[aria-label="查证结果"]')).toHaveLength(1);
  expect(api.mock.calls.every((call: any)=>!call[1]?.method)).toBe(true);
  w.unmount();
});
