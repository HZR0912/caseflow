import { mount, flushPromises } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import Assistant from '../src/AssistantConversation.vue';
import { ApiError } from '../src/session';
import { capabilityFixture } from './capability-fixture';
const root = '/v1/assistant/conversations';
const sid = '00000000-0000-4000-8000-000000000001';
const turnKey = '00000000-0000-4000-8000-000000000002';
function setup() {
  let saved = false;
  let denied = false;
  const result = {status:'waiting', mode:'structured', provider:'unconfigured', model:'unconfigured',
    usage:{model_calls:0, tool_calls:0}, result:{reason:'model_budget_not_authorized', observations:[]}};
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (denied) throw new ApiError('当前权限不足', 403);
    if (init?.method === 'POST') { saved = true; return result; }
    if (path === root) return {items: []};
    if (path.endsWith('/events')) return {items:[]};
    if (path.includes('/runs/')) return result;
    return {id:sid, business_type:'offboarding', version:1, turns:[{turn_key:turnKey, version:1, content:'办理需求'}],
      proposals:[], submissions:[], latest_run:saved?{turn_key:turnKey}:null};
  });
  return {api, deny: () => {denied=true;}};
}
it('requires explicit investigation, restores without paid replay, and truthfully labels fallback', async () => {
  const f=setup();
  const props={api:f.api, conversationId:sid, capabilities:capabilityFixture()};
  const w=mount(Assistant,{props}); await flushPromises();
  expect(f.api.mock.calls.some(([, i]) => i?.method)).toBe(false);
  await w.findAll('button').find(b=>b.text()==='查证本轮需求')!.trigger('click');
  await flushPromises();
  expect(w.get('[aria-label="查证结果"]').text()).toContain('结构化办理模式');
  expect(w.text()).toContain('尚未授权模型调用预算');
  const writes=f.api.mock.calls.filter(([,i])=>i?.method==='POST');
  expect(writes).toHaveLength(1);
  expect(JSON.parse(String(writes[0][1]?.body))).toEqual({turn_key:turnKey,expected_version:1});
  w.unmount();
  const restored=mount(Assistant,{props}); await flushPromises();
  expect(restored.text()).toContain('模型调用 0 次');
  expect(f.api.mock.calls.filter(([,i])=>i?.method==='POST')).toHaveLength(1);
  f.deny();
  await restored.findAll('button').find(b=>b.text()==='重新读取')!.trigger('click');
  await flushPromises();
  expect(restored.find('[aria-label="查证结果"]').exists()).toBe(false);
  expect(restored.text()).not.toContain('办理需求');
  restored.unmount();
});
it.each(['assistant_candidate_evidence_mismatch', 'assistant_fact_reference_invalid'])('shows honest waiting for %s', async (reason) => {
  const api = vi.fn(async (path: string) => {
    if (path === root) return {items:[]};
    if (path.endsWith('/events')) return {items:[]};
    if (path.includes('/runs/')) return {status:'waiting', mode:'test_model', provider:'explicit-double', model:'test', usage:{model_calls:3, tool_calls:2}, result:{reason, observations:[], decision:null}};
    return {id:sid,business_type:'offboarding',version:1,turns:[],proposals:[],submissions:[],latest_run:{turn_key:turnKey}};
  });
  const w=mount(Assistant,{props:{api,conversationId:sid,capabilities:capabilityFixture()}});
  await flushPromises();
  expect(w.text()).toContain('等待原因');
  expect(w.text()).toContain(reason==='assistant_candidate_evidence_mismatch'?'报价依据不一致':'事实引用字段与来源不匹配');
  expect(w.find('[aria-label="方案区"]').exists()).toBe(false);
  expect(w.text()).not.toContain('确认并提交');
  expect(api.mock.calls.every(([path])=>!path.endsWith('/submissions'))).toBe(true);
  w.unmount();
});
