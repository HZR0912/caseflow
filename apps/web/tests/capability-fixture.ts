import schema from "../src/workspace-capabilities.schema.json";
import type { WorkspaceCapabilities } from "../src/workspace-capabilities";

// Defaults are generated from the API schema, overrides are explicit test policy decisions.
export function capabilityFixture(
  overrides: Partial<WorkspaceCapabilities> = {},
): WorkspaceCapabilities {
  const value = Object.fromEntries(
    Object.entries(schema.properties).map(([name, spec]) => [
      name,
      (spec as any).type === "boolean"
        ? false
        : (spec as any).type === "array"
          ? []
          : "test",
    ]),
  );
  const denied = {
    can_start: false,
    can_read_candidates: false,
    scope: "none" as const,
    reason_code: "test_denied",
  };
  return {
    ...value,
    schema_version: 2,
    recommended_view: "workspace",
    businesses: {
      onboarding: denied,
      procurement: denied,
      offboarding: denied,
      role_change: denied,
    },
    views: {
      assistant: true,
      workspace: true,
      workspace_scope: "authorized",
      duty: "operations",
    },
    ...overrides,
  } as WorkspaceCapabilities;
}
export const employeeBusinesses: WorkspaceCapabilities["businesses"] = {
  onboarding: {
    can_start: true,
    can_read_candidates: true,
    scope: "self",
    reason_code: null,
  },
  procurement: {
    can_start: true,
    can_read_candidates: true,
    scope: "self",
    reason_code: null,
  },
  offboarding: {
    can_start: true,
    can_read_candidates: false,
    scope: "self",
    reason_code: "personnel_candidate_directory_not_available",
  },
  role_change: {
    can_start: true,
    can_read_candidates: false,
    scope: "self",
    reason_code: "personnel_candidate_directory_not_available",
  },
};
