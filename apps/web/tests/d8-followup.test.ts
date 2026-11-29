// Explicit component doubles; HTTP/PG/worker page evidence is separate.
import { mount, flushPromises } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import FollowupPanel from '../src/FollowupPanel.vue';
import { token, capabilities } from '../src/session';
afterEach(() => { vi.useRealTimers(); token.value = ''; capabilities.value = {}; });
function feed(events: any[], state = '业务成功', version = 'v1') {
  return { events, fact_version: version, cursor: 'opaque', has_more: false,
    facts: {progress: {label:state}, business: {}, corrections:[], plan_version:'approved-v1'}, actions:[] };
}
const event = (id: number, status = 'awaiting_approval') => ({id:'approval:req:'+id, sequence:id,status,occurred_at:'2026-11-09T00:00:00Z'});
const props = (api: any) => ({api, sessionId:'session',requestRef:{kind:'approval',id:'req'}});
it('deduplicates and sorts replay while taking current state only from projection', async () => {
  vi.useFakeTimers();
  let calls = 0;
  const api = vi.fn(async () => ++calls === 1 ? feed([event(2),event(1)]) : feed([event(2),event(3)]));
  const w = mount(FollowupPanel, {props:props(api)});
  await flushPromises();
  await vi.advanceTimersByTimeAsync(3000); await flushPromises();
  expect(w.findAll('[data-event-id]').map(e => e.attributes('data-event-id'))).toEqual(['approval:req:1','approval:req:2','approval:req:3']);
  expect(w.find('.followup-status').text()).toBe('业务成功');
  expect(api.mock.calls[1][0]).toContain('cursor=');
  expect(api.mock.calls.every(c => c.length === 1)).toBe(true);
  w.unmount();
});
it('clears sensitive content and rejects a late authorized response after identity change', async () => {
  let release!: (v:any)=>void;
  const api = vi.fn(() => new Promise(resolve => {release=resolve}));
  const w = mount(FollowupPanel,{props:props(api)});
  await flushPromises(); token.value = 'different'; await flushPromises();
  release(feed([], 'SECRET-old-scope')); await flushPromises();
  expect(w.text()).not.toContain('SECRET'); w.unmount();
});
it('invalid cursor explicitly clears and resynchronizes without silent gaps', async () => {
  vi.useFakeTimers(); let calls=0;
  const api = vi.fn(async () => {
    calls++; if(calls===2) throw Object.assign(new Error('assistant_followup_resync_required'),{code:'assistant_followup_resync_required'});
    return feed([event(calls)]);
  });
  const w=mount(FollowupPanel,{props:props(api)}); await flushPromises();
  await vi.advanceTimersByTimeAsync(3000); await flushPromises();
  expect(w.text()).toContain('重新同步'); expect(w.findAll('[data-event-id]')).toHaveLength(0);
  await vi.advanceTimersByTimeAsync(3000); await flushPromises();
  expect(api.mock.calls[2][0]).not.toContain('cursor='); w.unmount();
});
it('rejects late model explanation when current facts change', async () => {
  vi.useFakeTimers(); let release!:(v:any)=>void, version='old';
  const api=vi.fn(async (p:string) => p.endsWith('/explanations') ? new Promise(resolve=>{release=resolve}) : feed([], '当前事实', version));
  const w=mount(FollowupPanel,{props:props(api)}); await flushPromises();
  await w.findAll('button').find(b=>b.text()==='解释当前进度')!.trigger('click'); await flushPromises();
  version='new'; await vi.advanceTimersByTimeAsync(3000); await flushPromises();
  release({mode:'model',message:'STALE-ACTION'}); await flushPromises();
  expect(w.text()).not.toContain('STALE-ACTION'); w.unmount();
});
