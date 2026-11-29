// Explicit component stubs; real permissions and browser races have separate evidence.
import { mount, flushPromises } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import { yuanToCents, money } from '../src/money';
import DataState from '../src/DataState.vue';
import ProcurementWorkspace from '../src/ProcurementWorkspace.vue';
import { nextAction } from '../src/workflow';

it('uses the authorized list projection for the current procurement gate', () => {
  const text = nextAction({workflow_version:2,status:'awaiting_approval',current_gate:'procurement',candidate_ids:['lead'],business:{approval:{semantics:'主管业务确认'}}} as any);
  expect(text).toContain('主管业务确认');
  expect(text).not.toContain('安全审批人');
  expect(text).toContain('候选处理人（尚未指派）：lead');
});

it.each([['4999.99', 499999], ['5000', 500000], ['5000.01', 500001]])('converts %s exactly to cents', (yuan, cents) => {
  expect(yuanToCents(yuan as string)).toBe(cents);
  expect(money(cents as number)).not.toContain('未知');
});
it.each(['0.001', '-1', '1e3', 'NaN', '9007199254740992'])('rejects inexact or unsafe amount %s', value => {
  expect(() => yuanToCents(value)).toThrow();
});
it('keeps zero distinct from unknown and history missing', () => {
  const states = ['loading', 'empty', 'forbidden', 'network', 'history_missing', 'not_applicable', 'zero', 'unknown'];
  const texts = states.map(state => {
    const w = mount(DataState, { props: {state} });
    const text = w.text(); w.unmount(); return text;
  });
  expect(new Set(texts).size).toBe(states.length);
  expect(money(0)).toBe('¥0.00');
  expect(money(null)).toContain('未知');
});
it('revocation while account is pending cannot refill sensitive rows', async () => {
  vi.useFakeTimers();
  let allowed = true;
  let release!: (value: unknown) => void;
  const api = vi.fn(async (path: string) => {
    if (path.endsWith('/capabilities')) return {can_read_account: allowed};
    if (path.includes('/ledger')) return {items:[{id:1,entry_type:'opening',amount_cents:12345,balance_after_cents:12345}],next_after_id:null};
    if (path.endsWith('/account')) return new Promise(resolve => {release = resolve});
    throw new Error('unrelated request: '+path);
  });
  const w = mount(ProcurementWorkspace, {props:{api,identity:{id:'finance',tenant:'isolated'},mode:'ledger'}});
  try {
    await flushPromises();
    allowed = false;
    // Refresh must detect permission changes even while the initial account is pending.
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    release({balance_cents:12345,reconciled:true});
    await flushPromises();
    expect(w.text()).not.toContain('123.45');
    expect(w.text()).toContain('无权');
  } finally {w.unmount(); vi.useRealTimers();}
});
