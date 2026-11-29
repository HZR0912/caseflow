import { mount, flushPromises } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import { capabilityFixture } from "./capability-fixture";
const sid = "00000000-0000-4000-8000-000000000001";
const root = "/v1/assistant/conversations";
function fixture() {
  let version = 0;
  const turns: any[] = [];
  let lost = false;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      if (path.endsWith("/turns")) {
        if (!turns.some((t) => t.turn_key === body.turn_key)) {
          version++;
          turns.push({ ...body, version });
        }
        if (lost) {
          lost = false;
          throw new Error("网络连接失败");
        }
        return { version };
      }
      if (path.endsWith("/submissions"))
        return { request_ref: { kind: "personnel", id: "request" } };
    }
    if (path === root)
      return { items: [{ id: sid, business_type: "offboarding", version }] };
    if (path.endsWith("/events")) return { items: [] };
    return {
      id: sid,
      business_type: "offboarding",
      version,
      turns: [...turns],
      submissions: [],
      proposals: [],
    };
  });
  return {
    api,
    lose: () => {
      lost = true;
    },
  };
}
function button(w: any, label: string) {
  return w.findAll("button").find((b: any) => b.text() === label)!;
}
it("loads only server conversation state and does not interpret consent as submission", async () => {
  const f = fixture();
  const w = mount(Assistant, {
    props: {
      api: f.api,
      conversationId: sid,
      capabilities: capabilityFixture(),
    },
  });
  await flushPromises();
  expect(f.api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
  await w.get("textarea").setValue("好，继续");
  await button(w, "保存本轮需求").trigger("click");
  await flushPromises();
  expect(
    f.api.mock.calls.filter(([p, i]) => i?.method === "POST").map(([p]) => p),
  ).toEqual([root + "/" + sid + "/turns"]);
  w.unmount();
  const restored = mount(Assistant, {
    props: {
      api: f.api,
      conversationId: sid,
      capabilities: capabilityFixture(),
    },
  });
  await flushPromises();
  expect(restored.text()).toContain("好，继续");
  restored.unmount();
});
it("retains the original turn key and version after a lost response and reread", async () => {
  const f = fixture();
  const w = mount(Assistant, {
    props: {
      api: f.api,
      conversationId: sid,
      capabilities: capabilityFixture(),
    },
  });
  await flushPromises();
  await w.get("textarea").setValue("本轮内容");
  f.lose();
  await button(w, "保存本轮需求").trigger("click");
  await flushPromises();
  expect(w.find("textarea").exists()).toBe(true);
  expect((w.get("textarea").element as HTMLTextAreaElement).value).toBe(
    "本轮内容",
  );
  await button(w, "重新读取").trigger("click");
  await flushPromises();
  await button(w, "保存本轮需求").trigger("click");
  await flushPromises();
  const writes = f.api.mock.calls.filter(([, i]) => i?.method === "POST");
  expect(writes).toHaveLength(2);
  expect(writes[0][1]?.body).toBe(writes[1][1]?.body);
  expect(w.text()).toContain("会话版本 1");
  w.unmount();
});
it("cannot repopulate old private turns after the component is unmounted", async () => {
  let resolve!: (v: any) => void;
  const pending = new Promise((r) => {
    resolve = r;
  });
  const api = vi.fn(async (p: string) =>
    p === root ? { items: [] } : pending,
  );
  const w = mount(Assistant, {
    props: { api, conversationId: sid, capabilities: capabilityFixture() },
  });
  await flushPromises();
  w.unmount();
  resolve({ id: sid, turns: [{ content: "private" }] });
  await flushPromises();
  expect(api.mock.calls).toHaveLength(2);
});
