export type ThinkingMode = 'fast' | 'deep';

const storageKey = 'caseflow.assistant.thinking_mode';

export function readThinkingMode(): ThinkingMode {
  try {
    return localStorage.getItem(storageKey) === 'deep' ? 'deep' : 'fast';
  } catch {
    return 'fast';
  }
}

export function writeThinkingMode(mode: ThinkingMode): void {
  try {
    localStorage.setItem(storageKey, mode);
  } catch {
    // The current session can still use the in-memory preference.
  }
}

export function thinkingModeFields(mode: ThinkingMode) {
  return mode === 'deep' ? { thinking_mode: 'deep' as const } : {};
}
