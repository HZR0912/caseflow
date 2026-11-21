// Decimal text -> integer cents; never multiply a floating-point yuan value.
export function yuanToCents(value: string): number {
  const match = /^(0|[1-9]\d*)(?:\.(\d{1,2}))?$/.exec(value.trim());
  if (!match) throw new Error('请输入非负人民币金额，最多两位小数');
  const cents = BigInt(match[1]) * 100n + BigInt((match[2] || '').padEnd(2, '0'));
  if (cents > BigInt(Number.MAX_SAFE_INTEGER)) throw new Error('金额超出可精确处理范围');
  return Number(cents);
}
export const money = (cents?: number | null) => Number.isSafeInteger(cents)
  ? `¥${cents! < 0 ? '-' : ''}${Math.floor(Math.abs(cents!) / 100).toLocaleString('en-US')}.${String(Math.abs(cents!) % 100).padStart(2, '0')}`
  : '金额未知，尚未核验';
export const centsToYuan = (cents: number) => `${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, '0')}`;
