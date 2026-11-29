// Real page, real API/PG/OPA/worker/MockCorp and the operator's configured model.
// No route interception or replaced responses. Stops once the 办理单 is generated:
// this script never confirms or submits.
import { createRequire } from "node:module";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
const require = createRequire(path.resolve("apps/web/package.json"));
const { chromium, expect: baseExpect } = require("@playwright/test");
const expect = baseExpect.configure({ timeout: 30000 });
const config = JSON.parse(process.env.CASEFLOW_ASSISTANT_SAMPLE);
await mkdir(config.output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
const report = {
  result: "running",
  sends: [],
  requests: [],
  errors: [],
  sheet_generated: false,
};
page.on("pageerror", (e) => report.errors.push(String(e)));
page.on("response", (r) => {
  const u = new URL(r.url());
  if (u.pathname.startsWith("/v1/"))
    report.requests.push({
      path: u.pathname,
      method: r.request().method(),
      status: r.status(),
    });
});
const edit = () => page.getByLabel("采购方案编辑");
const generate = () =>
  edit().getByRole("button", { name: "按此建议生成办理单", exact: true });

// One send is one explicit click: it saves the turn and starts one bounded run.
async function send(goal) {
  await page.getByLabel("描述需求").fill(goal);
  const pending = page.waitForResponse(
    (r) => r.url().endsWith("/runs") && r.request().method() === "POST",
    { timeout: 70000 },
  );
  await page.getByRole("button", { name: "发送并查证", exact: true }).click();
  const response = await pending;
  const run =
    response.status() === 200
      ? await response.json()
      : { http_status: response.status() };
  await expect(
    page.getByRole("button", { name: "重新读取", exact: true }),
  ).toBeEnabled();
  await expect(page.getByLabel("查证结果")).toBeVisible();
  await expect(edit().locator("details.form-fallback")).toBeVisible();
  const decision = run.result?.decision || {};
  const state = (await generate().count())
    ? "complete"
    : (await edit().locator('[data-ask-type="person"] .choices button').count())
      ? "ask_assignee"
      : "incomplete";
  report.sends.push({
    goal,
    http_status: response.status(),
    status: run.status ?? null,
    mode: run.mode ?? null,
    reason: run.result?.reason ?? run.reason ?? null,
    usage: run.usage ?? null,
    candidate_action: decision.candidate?.action ?? null,
    draft: decision.procurement_draft ?? null,
    questions: decision.questions ?? [],
    run_level_choices: (decision.choices || []).length,
    protocols: (run.result?.model_responses || []).map((m) => m.protocol),
    tools: (run.result?.observations || []).map((o) => o.tool),
    page_state: state,
    assistant_text: await page.getByLabel("查证结果").innerText(),
    step_text: await edit().innerText(),
  });
  // Written after every send so the usage record survives an interrupted batch.
  await writeFile(
    path.join(config.output, "network-and-result.json"),
    JSON.stringify(report, null, 2),
  );
  await page.screenshot({
    path: path.join(config.output, `send-${report.sends.length}.png`),
  });
  return state;
}

try {
  await page.goto(config.baseUrl + "/approvals");
  await page.locator("#credential").fill("emp");
  await page.locator(".login-submit").click();
  const toggle = page.getByRole("button", { name: "办事助手", exact: true });
  await expect(toggle).toBeEnabled();
  if ((await toggle.getAttribute("aria-pressed")) !== "true")
    await toggle.click();
  await expect(page.getByLabel("会话区")).toBeVisible();
  await page
    .getByLabel("业务类型")
    .locator('[data-business="procurement"]')
    .click();
  await page.getByRole("button", { name: "新建办理会话", exact: true }).click();
  await expect(page.getByLabel("描述需求")).toBeVisible();
  // The server reports the model as usable, so the fallback notice is absent.
  report.unconfigured_notice = await page.getByText("未配置模型").count();
  expect(report.unconfigured_notice).toBe(0);

  let state = "incomplete";
  for (const goal of config.goals) {
    state = await send(goal);
    if (state !== "incomplete") break;
  }
  if (state === "ask_assignee") {
    report.assignee_buttons = await edit()
      .locator('[data-ask-type="person"] .choices button')
      .allInnerTexts();
    await edit()
      .locator('[data-ask-type="person"] .choices button')
      .filter({ hasText: "emp" })
      .first()
      .click();
    report.assignee_picked_in_conversation = true;
  }
  if (state !== "incomplete") {
    await expect(generate()).toBeEnabled();
    report.form_open_before_generate = await edit()
      .locator("details.form-fallback")
      .evaluate((e) => e.open);
    report.suggestion_text = await edit().getByTestId("procurement-sentence").innerText();
    await page.screenshot({
      path: path.join(config.output, "suggestion.png"),
    });
    const proposed = page.waitForResponse(
      (r) => r.url().endsWith("/proposals") && r.request().method() === "POST",
      { timeout: 60000 },
    );
    await generate().click();
    const res = await proposed;
    report.proposal_status = res.status();
    expect(res.status(), await res.text()).toBe(200);
    await expect(page.getByLabel("方案区")).toContainText("待你确认");
    await expect(
      page.getByRole("button", { name: "确认并提交", exact: true }),
    ).toBeEnabled();
    report.sheet_text = await page.getByLabel("方案区").innerText();
    report.sheet_generated = true;
    await page.screenshot({
      path: path.join(config.output, "sheet-desktop.png"),
    });
    // Generating the sheet saves a turn, which marks the investigation stale. While the
    // sheet is still valid the page must not ask the user to investigate again.
    report.run_text_after_sheet = await page.getByLabel("查证结果").innerText();
    expect(report.run_text_after_sheet).toContain("查证后已生成办理单");
    expect(report.run_text_after_sheet).not.toContain("重新查证");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({
      path: path.join(config.output, "sheet-mobile.png"),
      fullPage: true,
    });
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth + 1,
      ),
    ).toBe(true);
  }
  expect(
    report.requests.some(
      (r) =>
        /\/(confirmations|submissions)$/.test(r.path) && r.method === "POST",
    ),
  ).toBe(false);
  expect(report.errors).toEqual([]);
  // A run without a usable suggestion is recorded as such, not as a pass.
  report.result = report.sheet_generated ? "passed" : "no_usable_suggestion";
} catch (e) {
  report.result = "failed";
  report.failure = String(e);
  await page
    .screenshot({ path: path.join(config.output, "failure.png"), fullPage: true })
    .catch(() => {});
  throw e;
} finally {
  await writeFile(
    path.join(config.output, "network-and-result.json"),
    JSON.stringify(report, null, 2),
  );
  await browser.close();
}
