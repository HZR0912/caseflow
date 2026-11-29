import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import EvidenceExcerpt from "../src/EvidenceExcerpt.vue";
import { token } from "../src/session";

afterEach(() => vi.unstubAllGlobals());

const evidence = [
  {
    chunk_id: "travel-expense@2026.1#003",
    citation: "差旅费管理办法（2026.1）· 第三章 > 第 9 条 审批权限",
    quote: "单笔 2000 元以上需部门负责人审批。",
    char_start: 10,
    char_end: 30,
    superseded_by: ["2025.2"],
  },
];

const SOURCE_BODY =
  "第一章 总则\n第 9 条 审批权限\n单笔 2000 元以上需部门负责人审批。\n第 10 条 报销时限";
const SPAN_START = SOURCE_BODY.indexOf("单笔");
const SPAN_END = SPAN_START + "单笔 2000 元以上需部门负责人审批。".length;

function setup() {
  token.value = "secret";
  const fetch = vi.fn(async () => ({
    ok: true,
    json: async () => ({
      chunk_id: evidence[0].chunk_id,
      title: "差旅费管理办法",
      version: "2026.1",
      effective_date: "2026-01-01",
      superseded_date: null,
      source: "travel-expense@2026.1.md",
      body: SOURCE_BODY,
      char_start: SPAN_START,
      char_end: SPAN_END,
    }),
  }));
  vi.stubGlobal("fetch", fetch);
  return { wrapper: mount(EvidenceExcerpt, { props: { evidence } }), fetch };
}

it("loads the source document and highlights the retrieved span", async () => {
  const { wrapper, fetch } = setup();
  expect(fetch).not.toHaveBeenCalled();
  await wrapper.find("button.evidence-toggle").trigger("click");
  await flushPromises();

  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, init] = fetch.mock.calls[0] as any;
  expect(url).toBe("/v1/policies/chunk");
  expect(init.headers.Authorization).toBe("Bearer secret");
  expect(JSON.parse(init.body)).toEqual({
    chunk_id: evidence[0].chunk_id,
    quote: evidence[0].quote,
  });

  const mark = wrapper.find("mark");
  expect(mark.text()).toBe("单笔 2000 元以上需部门负责人审批。");
  expect(wrapper.find(".evidence-body").text()).toContain("第 10 条 报销时限");
});

it("shows the version conflict note without loading anything", () => {
  const { wrapper } = setup();
  expect(wrapper.find(".evidence-version").text()).toContain("2025.2");
  expect(wrapper.find(".evidence-version").text()).toContain("现行版本");
});

it("reports an integrity mismatch instead of rendering a wrong highlight", async () => {
  token.value = "secret";
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: false,
      status: 409,
      json: async () => ({ detail: "policy_quote_mismatch" }),
    })),
  );
  const wrapper = mount(EvidenceExcerpt, { props: { evidence } });
  await wrapper.find("button.evidence-toggle").trigger("click");
  await flushPromises();
  expect(wrapper.find('[role="alert"]').text()).toContain("不一致");
  expect(wrapper.find("mark").exists()).toBe(false);
});

it("does not refetch the same chunk on a second toggle", async () => {
  const { wrapper, fetch } = setup();
  const toggle = wrapper.find("button.evidence-toggle");
  await toggle.trigger("click");
  await flushPromises();
  await toggle.trigger("click");
  await flushPromises();
  await toggle.trigger("click");
  await flushPromises();
  expect(fetch).toHaveBeenCalledTimes(1);
});
