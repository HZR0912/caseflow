import { mount, flushPromises } from "@vue/test-utils";
import { it, expect, vi } from "vitest";
import OnboardingAssistant from "../src/OnboardingAssistant.vue";

it("keeps the editor hidden until catalog and restored selections are ready", async () => {
  let release!: (v: any) => void;
  const pending = new Promise((resolve) => {
    release = resolve;
  });
  const api = vi.fn(async (path: string) => {
    if (path.endsWith("/onboarding-options")) return fixture();
    if (path.endsWith("/onboarding-batch")) return null;
    if (path.endsWith("/catalog")) return pending;
    return {};
  });
  const w = mount(OnboardingAssistant, {
    props: {
      api,
      conversation: {
        id: "s",
        version: 1,
        turns: [{ content: "办理入职", version: 1 }],
        submissions: [],
      },
    },
  });
  await flushPromises();
  expect(w.find("select").exists()).toBe(false);
  release({ items: [] });
  await flushPromises();
  await w.findAll("select")[0].setValue(["a"]);
  await flushPromises();
  expect(
    (w.findAll("select")[0].element as HTMLSelectElement).selectedOptions[0]
      .value,
  ).toBe("a");
  w.unmount();
});

function fixture(overrides: any = {}) {
  return {
    mode: "structured",
    interpretation: { server_date: "2026-11-06", proposed: {} },
    corrections: [],
    hr_entry: "/approvals#new",
    suggested_person_ids: [],
    people: [
      {
        person_id: "a",
        display_name: "甲",
        department_id: "front",
        job_role: "engineer",
        version: 1,
        template_version: 2,
        confirmed_by: "hr",
        confirmed_at: "2026-11-06T00:00:00Z",
        employment_start: "2026-11-05",
        employment_end: "2026-12-31",
        permission: "read",
        ready: true,
        resources: [{ id: "repo", name: "可信仓库", kind: "repos" }],
        requested_changes: {},
      },
    ],
    ...overrides,
  };
}
function harness(options: any, batch: any = null, modelRun: any = null) {
  const api = vi.fn(async (path: string, _init?: RequestInit): Promise<any> => {
    if (path.endsWith("/onboarding-options")) return options;
    if (path.endsWith("/onboarding-batch")) return batch;
    if (path.endsWith("/catalog"))
      return { items: [{ item_id: "design", name: "Design", vendor: "Corp" }] };
    if (path.endsWith("/turns")) return { version: 2 };
    return {};
  });
  const w = mount(OnboardingAssistant, {
    props: {
      api,
      modelRun,
      conversation: {
        id: "s",
        version: 1,
        turns: [{ content: "办理入职", version: 1 }],
        submissions: [],
      },
    },
  });
  return { w, api };
}
it("shows missing HR evidence without inventing a person or writing", async () => {
  const { w, api } = harness(fixture({ people: [] }));
  await flushPromises();
  expect(w.text()).toContain("等待 HR 确认");
  expect(
    w
      .findAll("button")
      .find((b) => b.text() === "核对依据并预演入职方案")!
      .attributes("disabled"),
  ).toBeDefined();
  expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
  w.unmount();
});

function modelSuggestion() {
  return {
    mode: "model",
    status: "completed",
    source_version: 1,
    turn_key: "model-turn",
    result: {
      decision: {
        candidate: {
          action: "prepare_onboarding",
          evidence: ["e0.0", "e1.0", "e2.0"],
        },
        facts: [
          {
            field: "item",
            value: "design",
            source: "e2.0",
            source_field: "item_id",
          },
        ],
      },
      observations: [
        {
          expires_at: "2099-01-01T00:00:00Z",
          items: [
            {
              ref: "e0.0",
              kind: "person",
              data: { person_id: "a", version: 1 },
            },
            {
              ref: "e1.0",
              kind: "template",
              data: { person_id: "a", template_version: 2 },
            },
            { ref: "e2.0", kind: "item", data: { item_id: "design" } },
          ],
        },
      ],
    },
  };
}
it("carries the validated model person and item into the draft and original proposal", async () => {
  const { w, api } = harness(fixture(), null, modelSuggestion());
  await flushPromises();
  expect(
    (w.findAll("select")[0].element as HTMLSelectElement).selectedOptions[0]
      ?.value,
  ).toBe("a");
  expect(
    (w.findAll("select")[1].element as HTMLSelectElement).selectedOptions[0]
      ?.value,
  ).toBe("design");
  await w
    .findAll("button")
    .find((b) => b.text() === "核对依据并预演入职方案")!
    .trigger("click");
  await flushPromises();
  const turn = JSON.parse(
    String(api.mock.calls.find(([p]) => p.endsWith("/turns"))![1]?.body),
  );
  expect(JSON.parse(turn.facts.onboarding_draft).model_source.turn_key).toBe(
    "model-turn",
  );
  const body = JSON.parse(
    String(api.mock.calls.find(([p]) => p.endsWith("/proposals"))![1]?.body),
  );
  expect(body.request.target_person_ids).toEqual(["a"]);
  expect(body.request.procurement.lines[0].item_id).toBe("design");
  expect(
    api.mock.calls.some(([p]) => /confirmations|submissions/.test(p)),
  ).toBe(false);
  w.unmount();
});
it.each(["stale", "changed_hr", "changed_template", "expired", "waiting"])(
  "does not adopt %s model evidence",
  async (reason) => {
    const r = modelSuggestion();
    if (reason === "stale") r.source_version = 0;
    if (reason === "changed_hr")
      r.result.observations[0].items[0].data.version = 2;
    if (reason === "changed_template")
      r.result.observations[0].items[1].data.template_version = 3;
    if (reason === "expired")
      r.result.observations[0].expires_at = "2000-01-01T00:00:00Z";
    if (reason === "waiting") r.status = "waiting";
    const { w, api } = harness(fixture(), null, r);
    await flushPromises();
    expect(
      (w.findAll("select")[0].element as HTMLSelectElement).selectedOptions,
    ).toHaveLength(0);
    expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
    w.unmount();
  },
);
it("requires a person choice and submits trusted target without asking for resource IDs", async () => {
  const { w, api } = harness(fixture());
  await flushPromises();
  const prepare = () =>
    w.findAll("button").find((b) => b.text() === "核对依据并预演入职方案")!;
  await prepare().trigger("click");
  await flushPromises();
  expect(w.get('[role="alert"]').text()).toContain("明确选择");
  await w.findAll("select")[0].setValue(["a"]);
  await prepare().trigger("click");
  await flushPromises();
  const body = JSON.parse(
    String(api.mock.calls.find(([p]) => p.endsWith("/proposals"))![1]?.body),
  );
  expect(body.request.target_person_ids).toEqual(["a"]);
  expect(body.request.facts).toEqual({});
  expect(JSON.stringify(body)).not.toContain("repo_id");
  expect(w.text()).toContain("人事 v1 / 岗位模板 v2");
  w.unmount();
});
it("blocks conversational date/template conflicts before business writes", async () => {
  const o = fixture();
  o.people[0].requested_changes = { start_date: "2026-11-07" };
  const { w, api } = harness(o);
  await flushPromises();
  await w.findAll("select")[0].setValue(["a"]);
  await w
    .findAll("button")
    .find((b) => b.text() === "核对依据并预演入职方案")!
    .trigger("click");
  await flushPromises();
  expect(w.get('[role="alert"]').text()).toContain("HR 确认");
  expect(api.mock.calls.some(([, i]) => i?.method === "POST")).toBe(false);
  w.unmount();
});
it("coordinates multiple people before any individual proposal", async () => {
  const o = fixture();
  o.people.push({ ...o.people[0], person_id: "b", display_name: "乙" });
  const { w, api } = harness(o);
  await flushPromises();
  await w.findAll("select")[0].setValue(["a", "b"]);
  await w
    .findAll("button")
    .find((b) => b.text() === "建立逐人关联批次")!
    .trigger("click");
  await flushPromises();
  const call = api.mock.calls.find(
    ([p, i]) => p.endsWith("/onboarding-batch") && i?.method === "POST",
  )!;
  expect(JSON.parse(String(call[1]?.body)).person_ids).toEqual(["a", "b"]);
  expect(api.mock.calls.some(([p]) => p.endsWith("/proposals"))).toBe(false);
  w.unmount();
});

it("links each batch request through the original compatible detail route", async () => {
  const { w } = harness(fixture(), {
    id: "batch",
    root_session_id: "s",
    item_ids: [],
    demand: null,
    members: [
      {
        person_id: "a",
        session_id: "child",
        requests: [{ id: "original-req", status: "queued" }],
      },
    ],
  });
  await flushPromises();
  expect(w.get('a[href="/approvals#request/original-req"]').text()).toBe(
    "original-req",
  );
  expect(w.get('a[href="/approvals#new"]').text()).toContain("原入职入口");
  w.unmount();
});

it("requires an explicit HR click and retains the trusted identity and optimistic version", async () => {
  const o = fixture({
    can_confirm_hr: true,
    hr_confirmation_api: "/v1/onboarding/personnel",
  });
  o.people[0].username = "trusted_a";
  o.people[0].requested_changes = { start_date: "2026-11-07" };
  const { w, api } = harness(o);
  await flushPromises();
  await w.findAll("select")[0].setValue(["a"]);
  expect(api.mock.calls.some(([, i]) => i?.method === "PUT")).toBe(false);
  await w
    .findAll("button")
    .find((b) => b.text().includes("确认所选人事日期"))!
    .trigger("click");
  await flushPromises();
  const call = api.mock.calls.find(
    ([p, i]) => p === "/v1/onboarding/personnel" && i?.method === "PUT",
  )!;
  expect(JSON.parse(String(call[1]?.body))).toMatchObject({
    person_id: "a",
    username: "trusted_a",
    employment_start: "2026-11-07",
    expected_version: 1,
  });
  expect(api.mock.calls.some(([p]) => p.endsWith("/proposals"))).toBe(false);
  w.unmount();
});

it("does not expose HR writes to an employee or guess an unknown template resource", async () => {
  const o = fixture();
  o.people[0].requested_changes = { resource_change: "未知仓库" };
  const first = harness(o);
  await flushPromises();
  await first.w.findAll("select")[0].setValue(["a"]);
  expect(first.w.text()).not.toContain("确认岗位模板变更");
  first.w.unmount();
  const second = harness({ ...o, can_confirm_hr: true });
  await flushPromises();
  await second.w.findAll("select")[0].setValue(["a"]);
  await second.w
    .findAll("button")
    .find((b) => b.text().includes("确认岗位模板变更"))!
    .trigger("click");
  await flushPromises();
  expect(second.w.get('[role="alert"]').text()).toContain(
    "同名或未知资源不能猜选",
  );
  expect(second.api.mock.calls.some(([, i]) => i?.method === "PUT")).toBe(
    false,
  );
  second.w.unmount();
});
