// Real pages and service responses; no response interception or business substitution.
import { createRequire } from "node:module";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
const require = createRequire(path.resolve("apps/web/package.json"));
const { chromium, expect } = require("@playwright/test");
const config = JSON.parse(process.env.CASEFLOW_D4_BROWSER);
await mkdir(config.output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const page = await browser.newPage({
  viewport: { width: config.mobile ? 390 : 1440, height: 1000 },
});
const report = {
  result: "running",
  action: config.action,
  requests: [],
  errors: [],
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
try {
  await page.goto(config.baseUrl + "/approvals" + (config.hash || ""));
  await page.locator("#credential").fill(config.actor || "emp");
  await page.locator(".login-submit").click();
  await page.getByRole("button", { name: "办事助手", exact: true }).click();
  if (config.hash)
    await page.evaluate((hash) => {
      location.hash = hash;
    }, config.hash);
  if (config.action === "model_suggest") {
    await page.getByLabel("业务类型").locator('[data-business="procurement"]').click();
    await page.getByRole("button", { name: "新建办理会话", exact: true }).click();
    await page.getByLabel("描述需求").fill(config.goal);
    await page.getByRole("button", { name: "保存本轮需求", exact: true }).click();
    const response = page.waitForResponse(r => r.url().endsWith("/runs") && r.request().method() === "POST");
    await page.getByRole("button", { name: "查证本轮需求", exact: true }).click();
    const res = await response;
    expect(res.status()).toBe(200);
    report.model_run = await res.json();
    expect(report.model_run.mode).toBe("model");
    expect(report.model_run.status).toBe("completed");
    expect(report.model_run.usage.known).toBe(true);
    await expect(page.getByLabel("查证结果")).toContainText("查证完成");
    report.hash = new URL(page.url()).hash;
    expect(report.requests.some(r => /\/(proposals|confirmations|submissions)$/.test(r.path) && r.method === "POST")).toBe(false);
  } else if (config.action === "prepare" || config.action === "prepare_model") {
    if (!config.hash) {
      await page.getByLabel("业务类型").locator('[data-business="procurement"]').click();
      await page
        .getByRole("button", { name: "新建办理会话", exact: true })
        .click();
    }
    if (config.action === "prepare") {
    await page.getByLabel("描述需求").fill(config.goal);
    await page
      .getByRole("button", { name: "保存本轮需求", exact: true })
      .click();
    }
    await expect(
      page.getByRole("button", { name: "重新读取", exact: true }),
    ).toBeEnabled();
    const edit = page.getByLabel("采购方案编辑");
    await openForm(edit);
    await expect(edit.getByLabel("选择商品").first()).toBeVisible();
    if (config.action === "prepare_model") {
      const draft = config.modelDraft;
      await expect(edit.getByLabel("采购用途", { exact: true })).toHaveValue(draft.purpose);
      await expect(edit.locator("fieldset")).toHaveCount(draft.item_ids.length);
      for (const [index, id] of draft.item_ids.entries()) {
        const field = edit.locator("fieldset").nth(index);
        await expect(field.getByLabel("选择商品", { exact: true })).toHaveValue(id);
        await expect(field.getByLabel("席位数量", { exact: true })).toHaveValue(String(draft.quantity));
        await field.getByLabel("确认使用人", { exact: true }).selectOption(config.people);
        await expect(field.getByRole("checkbox")).toBeChecked();
      }
      report.model_to_form = { ...draft, confirmed_people: config.people, fields_overwritten_by_test: [] };
    } else {
      await edit.getByLabel("采购用途", { exact: true }).fill(config.purpose);
    for (const [index, line] of config.lines.entries()) {
      if (index >= (await edit.locator("fieldset").count()))
        await edit
          .getByRole("button", { name: "增加方案商品", exact: true })
          .click();
      const field = edit.locator("fieldset").nth(index);
      await field
        .getByLabel("选择商品", { exact: true })
        .selectOption(line.item_id);
      await field
        .getByLabel("席位数量", { exact: true })
        .fill(String(line.quantity));
      await field
        .getByLabel("确认使用人", { exact: true })
        .selectOption(line.assignee_ids);
      await field.getByRole("checkbox").setChecked(line.reuse !== false);
    }
    }
    if (config.revisionOf)
      await edit
        .getByLabel("原申请后继", { exact: true })
        .selectOption(config.revisionOf);
    if (config.exception)
      await edit
        .getByLabel("例外业务说明（原制度要求时填写）")
        .fill(config.exception);
    const proposalResponse = page.waitForResponse(r => r.url().endsWith("/proposals") && r.request().method() === "POST");
    await edit
      .getByRole("button", { name: "取得报价并预演新方案", exact: true })
      .click();
    const proposed = await proposalResponse;
    report.proposal_status = proposed.status();
    if (config.action === "prepare_model") {
      const input = proposed.request().postDataJSON();
      report.proposal_input = { ...input, request: { ...input.request, lines: input.request.lines.map(({quote, ...line}) => ({...line, has_supplier_quote: !!quote})) } };
      expect(input.request.purpose).toBe(config.modelDraft.purpose);
      expect(input.request.lines.map(l => l.item_id)).toEqual(config.modelDraft.item_ids);
      expect(input.request.lines.every(l => l.quantity === config.modelDraft.quantity)).toBe(true);
    }
    await expect(page.getByLabel("方案区")).toContainText(
      "完整采购预演已完成",
      { timeout: 30000 },
    );
    await expect(
      page.getByRole("button", { name: "确认并提交", exact: true }),
    ).toBeEnabled();
    report.hash = new URL(page.url()).hash;
    report.revision = await page.getByLabel("方案区").innerText();
  } else if (
    config.action === "submit" ||
    config.action === "confirm_blocked"
  ) {
    // r5 (2026-11-11): one explicit click confirms the shown version and submits it under
    // the confirmation key; register the submission wait before clicking.
    const response =
      config.action === "submit"
        ? page.waitForResponse(
            (r) =>
              r.url().endsWith("/submissions") &&
              r.request().method() === "POST",
          )
        : null;
    await page
      .getByRole("button", { name: "确认并提交", exact: true })
      .click();
    if (config.action === "confirm_blocked") {
      await expect(page.getByRole("alert")).toBeVisible({ timeout: 30000 });
      expect(
        report.requests.some(
          (r) => r.path.endsWith("/confirmations") && r.status === 409,
        ),
      ).toBe(true);
      // A refused confirmation must not be followed by a submission.
      expect(
        report.requests.some(
          (r) => r.path.endsWith("/submissions") && r.method === "POST",
        ),
      ).toBe(false);
    } else {
      const res = await response;
      expect(res.status()).toBe(200);
      report.submission = (await res.json()).request_ref;
      await expect(page.getByLabel("活动区")).toContainText(
        report.submission.id,
      );
      await page.reload();
      await page.locator("#credential").fill(config.actor || "emp");
      await page.locator(".login-submit").click();
      await expect(page.getByLabel("活动区")).toContainText(
        report.submission.id,
      );
      expect(
        report.requests.filter(
          (r) => r.path.endsWith("/submissions") && r.method === "POST",
        ),
      ).toHaveLength(1);
    }
  } else if (config.action === "result") {
    await expect(page.getByLabel("真实采购交付").last()).toContainText(
      config.expected || "已按回执完成交付",
      { timeout: 20000 },
    );
  }
  await page.screenshot({
    path: path.join(config.output, "page.png"),
    fullPage: true,
  });
  if (config.action === "model_suggest") {
    await page.setViewportSize({width:390, height:1000});
    await page.screenshot({path:path.join(config.output,"mobile.png"),fullPage:true});
  }
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
  expect(report.errors).toEqual([]);
  report.result = "passed";
} catch (e) {
  report.result = "failed";
  report.failure = String(e);
  await page
    .screenshot({
      path: path.join(config.output, "failure.png"),
      fullPage: true,
    })
    .catch(() => {});
  throw e;
} finally {
  await writeFile(
    path.join(config.output, "network-and-result.json"),
    JSON.stringify(report, null, 2),
  );
  await browser.close();
}
