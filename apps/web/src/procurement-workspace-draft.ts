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
