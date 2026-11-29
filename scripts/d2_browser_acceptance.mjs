// Real Edge/API/PG; no route interception, no replaced business responses.
import { createRequire } from "node:module";
import { mkdir, writeFile, readFile } from "node:fs/promises";
import path from "node:path";
const require = createRequire(path.resolve("apps/web/package.json"));
const { chromium, expect } = require("@playwright/test");
const config = JSON.parse(process.env.CASEFLOW_D2_BROWSER);
await mkdir(config.output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const report = { result: "running", requests: [], errors: [] };
// r6 (2026-11-12): the business form is a collapsed fallback inside the conversation.
// Open it before using its fields; the component can remount while the page settles.
async function openForm(scope) {
  const form = scope.locator("details.form-fallback").first();
  await expect(async () => {
    if (!(await form.evaluate((e) => e.open, null, { timeout: 2000 })))
      await form.locator("summary").first().click({ timeout: 2000 });
    expect(await form.evaluate((e) => e.open, null, { timeout: 2000 })).toBe(true);
  }).toPass({ timeout: 30000 });
}
let page;
try {
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
  });
  page = await context.newPage();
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
  async function login(actor) {
    await page.locator("#credential").fill(actor);
    await page.locator(".login-submit").click();
    await expect(
      page.locator(".interface-switch button").first(),
    ).toBeEnabled();
  }
  await page.goto(config.baseUrl + "/approvals");
  await login("emp");
  await page.getByLabel("业务类型").locator('[data-business="offboarding"]').click();
  await page.getByRole("button", { name: "新建办理会话", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "保存本轮需求" }),
  ).toBeVisible();
  const url = page.url();
  const sid = new URL(url).hash.split("/").at(-1);
  await page.getByLabel("描述需求").fill("D2 持久办理，请按确认字段发起交接。");
  await page.getByRole("button", { name: "保存本轮需求" }).click();
  await expect(page.getByLabel("对话区")).toContainText("会话版本 1");
  await openForm(page.getByLabel("对话区"));
  await page.getByLabel("目标人员编号").fill("emp");
  await page.getByLabel("拟生效时间").fill("2026-11-10T09:00");
  await page.getByRole("button", { name: "生成新方案版本" }).click();
  await expect(page.getByLabel("方案区")).toContainText("方案版本 1");
  // r5 (2026-11-11): one explicit click confirms the shown version and submits it under
  // the confirmation key. The replay button stays available afterwards.
  await page.getByRole("button", { name: "确认并提交", exact: true }).click();
  await expect(page.getByLabel("活动区")).toContainText("已关联申请");
  await expect(
    page.getByRole("button", { name: "提交或恢复原确认申请" }),
  ).toBeEnabled();
  await page.screenshot({
    path: path.join(config.output, "desktop-submitted.png"),
    fullPage: true,
  });
  const first = await page
    .getByLabel("活动区")
    .getByRole("link")
    .getAttribute("href");
  await writeFile(
    path.join(config.output, "restart-request.json"),
    JSON.stringify({ sid, request: first }),
  );
  for (let i = 0; i < 600; i++) {
    try {
      await readFile(path.join(config.output, "restarted.json"));
      break;
    } catch {
      await new Promise((r) => setTimeout(r, 100));
      if (i === 599) throw Error("restart timed out");
    }
  }
  await page.reload();
  await login("emp");
  await expect(page.getByLabel("活动区")).toContainText("已关联申请");
  await expect(page.getByLabel("对话区")).toContainText("D2 持久办理");
  expect(
    await page.getByLabel("活动区").getByRole("link").getAttribute("href"),
  ).toBe(first);
  await page.getByRole("button", { name: "提交或恢复原确认申请" }).click();
  await expect(page.getByRole("button", { name: "重新读取" })).toBeEnabled();
  expect(await page.getByLabel("活动区").getByRole("link").count()).toBe(1);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({
    path: path.join(config.output, "mobile-restored.png"),
    fullPage: true,
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
  const local = await page.evaluate(() => Object.keys(localStorage));
  expect(local.every((k) => k.startsWith("caseflow:view:v1:"))).toBe(true);
  const other = await browser.newContext();
  const otherPage = await other.newPage();
  await otherPage.goto(url);
  await otherPage.locator("#credential").fill("hr");
  await otherPage.locator(".login-submit").click();
  await expect(otherPage.getByRole("alert")).toBeVisible();
  expect(await otherPage.locator("body").innerText()).not.toContain(
    "D2 持久办理",
  );
  const denied = await otherPage.request.get(
    config.baseUrl + "/v1/assistant/conversations/" + sid,
    { headers: { Authorization: "Bearer hr" } },
  );
  expect(denied.status()).toBe(404);
  await otherPage.screenshot({
    path: path.join(config.output, "foreign-private-denied.png"),
    fullPage: true,
  });
  await other.close();
  report.sid = sid;
  report.request = first;
  report.restartRecovered = true;
  expect(report.errors).toEqual([]);
  report.result = "passed";
} catch (e) {
  report.result = "failed";
  report.failure = String(e);
  if (page)
    await page.screenshot({
      path: path.join(config.output, "failure.png"),
      fullPage: true,
    });
  throw e;
} finally {
  await writeFile(
    path.join(config.output, "network-and-result.json"),
    JSON.stringify(report, null, 2),
  );
  await browser.close();
}
