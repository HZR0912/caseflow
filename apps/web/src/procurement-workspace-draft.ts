export type WorkspaceDraftLine = {
  item_id: string;
  quantity: number;
  assignee_ids: string[];
  reuse?: boolean;
};

export type WorkspaceDemand = {
  lines: WorkspaceDraftLine[];
  purpose: string;
  budget_cents: number | null;
  assignment_intent: "assign_now" | "buy_then_assign";
};

export type ProcurementWorkspaceState = {
  version: number;
  draft: WorkspaceDemand | null;
  request_ref: { kind: "approval"; id: string } | null;
  changed_fields?: ("lines" | "purpose")[];
};

export function procurementWorkspacePath(id: string) {
  return `/v1/assistant/conversations/${encodeURIComponent(id)}/procurement-workspace`;
}

type WorkspaceSubmitBody = {
  expected_version: number;
  draft: WorkspaceDemand;
  expected_total_cents: number;
  exception_reason: string | null;
} & ({ quote: string } | { quotes: (string | null)[]; allocation_digest: string });

export type WorkspaceSubmitAttempt = { key: string; body: WorkspaceSubmitBody };

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export function workspaceAttemptSlot(tenant: unknown, id: unknown, sid?: string) {
  if (typeof tenant !== "string" || !tenant.trim() || typeof id !== "string" || !id.trim() ||
      typeof sid !== "string" || !sid.trim()) return undefined;
  return `caseflow:procurement-workspace:attempt:v1:${JSON.stringify([tenant, id, uuid.test(sid) ? sid.toLowerCase() : sid])}`;
}

function fields(value: unknown, required: string[], optional: string[] = []): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value) &&
    required.every((key) => Object.hasOwn(value, key)) &&
    Object.keys(value).every((key) => required.includes(key) || optional.includes(key));
}

const integer = (value: unknown, min = 0, max = Number.MAX_SAFE_INTEGER) =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max;
const text = (value: unknown, min: number, max: number) => {
  if (typeof value !== "string") return false;
  const length = [...value].length;
  return length >= min && length <= max;
};

// Validate the v1 envelope against the Submit wire shape, without rebuilding its original body.
function isWorkspaceAttempt(value: unknown): value is WorkspaceSubmitAttempt {
  if (!fields(value, ["key", "body"]) || typeof value.key !== "string" || !uuid.test(value.key)) return false;
  const { body } = value;
  if (!fields(body, ["expected_version", "draft", "expected_total_cents", "exception_reason"],
    ["quote", "quotes", "allocation_digest"]) ||
      !integer(body.expected_version) || !integer(body.expected_total_cents) ||
      (body.exception_reason !== null && !text(body.exception_reason, 1, 500))) return false;
  const { draft } = body;
  if (!fields(draft, ["lines", "purpose", "budget_cents", "assignment_intent"]) ||
      !text(draft.purpose, 0, 500) || (draft.budget_cents !== null && !integer(draft.budget_cents)) ||
      (draft.assignment_intent !== "assign_now" && draft.assignment_intent !== "buy_then_assign") ||
      !Array.isArray(draft.lines) || draft.lines.length < 1 || draft.lines.length > 5 ||
      !draft.lines.every((line) => fields(line, ["item_id", "quantity", "assignee_ids"], ["reuse"]) &&
        text(line.item_id, 1, 64) && integer(line.quantity, 1, 10) &&
        Array.isArray(line.assignee_ids) && line.assignee_ids.length <= 10 &&
        line.assignee_ids.every((id) => text(id, 1, 100)) &&
        (!Object.hasOwn(line, "reuse") || typeof line.reuse === "boolean"))) return false;
  if (Object.hasOwn(body, "quote")) {
    return text(body.quote, 1, 8192) && draft.lines.length === 1 &&
      !Object.hasOwn(body, "quotes") && !Object.hasOwn(body, "allocation_digest");
  }
  return Array.isArray(body.quotes) && body.quotes.length === draft.lines.length &&
    body.quotes.every((token) => token === null || text(token, 1, 8192)) &&
    typeof body.allocation_digest === "string" && /^[0-9a-f]{64}$/.test(body.allocation_digest);
}

export function readWorkspaceAttempt(slot: string): WorkspaceSubmitAttempt | undefined {
  const raw = sessionStorage.getItem(slot);
  if (raw === null) return;
  let value: unknown;
  try { value = JSON.parse(raw); } catch { /* Fail closed below. */ }
  if (!isWorkspaceAttempt(value)) throw new Error("原提交记录已损坏，无法安全重试。");
  return value;
}

export function persistWorkspaceAttempt(slot: string, attempt: WorkspaceSubmitAttempt, retry: boolean) {
  if (!isWorkspaceAttempt(attempt)) throw new Error("提交内容不完整，请重新核对报价和草稿。");
  const prior = readWorkspaceAttempt(slot);
  const raw = JSON.stringify(attempt);
  if (retry ? JSON.stringify(prior) !== raw : prior !== undefined) {
    throw new Error("原提交记录已变化，未发送提交。");
  }
  sessionStorage.setItem(slot, raw);
}

export function clearWorkspaceAttempt(slot: string, attempt: WorkspaceSubmitAttempt) {
  const prior = readWorkspaceAttempt(slot);
  if (!prior) return;
  if (JSON.stringify(prior) !== JSON.stringify(attempt)) {
    throw new Error("原提交记录已变化，无法安全清理。");
  }
  sessionStorage.removeItem(slot);
}
