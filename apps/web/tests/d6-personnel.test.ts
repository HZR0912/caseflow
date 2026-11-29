import { mount, flushPromises } from "@vue/test-utils";
import { it, expect, vi } from "vitest";
import PersonnelAssistant from "../src/PersonnelAssistant.vue";

function fixture(blocked = false) {
  const request = {
    target_person_id: "legal-person",
    model_source: { turn_key: "t", evidence: ["e1.0", "e2.0"] },
    suggested_recipients: [],
    proposed_effective_at: "2026-12-02T01:00:00Z",
    access_expires_at: "2026-12-02T02:00:00Z",
  };
  const draft = {
    operation: "temporary_access",
    request,
    changes: [{ system: "code", resource_id: "repo", destination: "grant" }],
    templates: [],
    evidence: ["e1.0", "e2.0"],
  };
  return {
    draft,
    run: {
      turn_key: "t",
      status: "completed",
      result: {
        decision: {
          blockers: blocked
            ? ["identity:inventory_incomplete:missing_page"]
            : [],
          personnel_draft: blocked ? undefined : draft,
        },
        observations: [
          {
            tool: "personnel_context",
            items: [
              {
                data: {
                  snapshot_id: "snapshot",
                  systems: {
                    identity: {
                      complete: !blocked,
                      status: blocked ? "partial" : "complete",
                    },
                  },
                },
              },
            ],
          },
        ],
      },
    },
  };
}

it("uses the revalidated server candidate unchanged and retains its proposal key on retry", async () => {
  const f = fixture();
  let attempts = 0;
  const api = vi.fn(async (path: string) => {
    if (path.includes("/personnel-draft/")) return f.draft;
    if (++attempts === 1) throw new Error("response lost");
    return {};
  });
  const w = mount(PersonnelAssistant, {
    props: { api, conversation: { id: "s", version: 1 }, modelRun: f.run },
  });
  await w.find("button").trigger("click");
  await flushPromises();
  await w.find("button").trigger("click");
  await flushPromises();
  const writes = api.mock.calls.filter(([path]) => path.endsWith("/proposals"));
  expect(writes).toHaveLength(2);
  const calls = api.mock.calls as unknown as [string, RequestInit][];
  const bodies = calls
    .filter(([p]) => p.endsWith("/proposals"))
    .map(([, init]) => JSON.parse(init.body as string));
  expect(bodies[0]).toEqual(bodies[1]);
  expect(bodies[0].request).toEqual(f.draft.request);
  expect(w.emitted("changed")).toHaveLength(1);
  expect(w.text()).toContain("Asia/Shanghai");
  w.unmount();
});

it("renders incomplete inventory and keeps a blocked model response read-only", () => {
  const f = fixture(true),
    api = vi.fn();
  const w = mount(PersonnelAssistant, {
    props: { api, conversation: { id: "s", version: 1 }, modelRun: f.run },
  });
  expect(w.text()).toContain("盘点未完成");
  expect(w.text()).toContain("identity:inventory_incomplete:missing_page");
  expect(w.find("button").exists()).toBe(false);
  expect(api).not.toHaveBeenCalled();
  w.unmount();
});
