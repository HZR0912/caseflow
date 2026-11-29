// Actual same-origin P6 pages; no intercepted routes or fabricated responses.
import { createRequire } from "node:module";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "apps/web/package.json"));
const { chromium, expect: baseExpect } = require("@playwright/test");
const expect = baseExpect.configure({ timeout: 30000 });
const input = JSON.parse(process.env.CASEFLOW_P6_BROWSER);
await mkdir(input.output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const page = await browser.newPage({
  viewport: { width: input.mobile ? 390 : 1440, height: 1080 },
});
page.setDefaultTimeout(30000);
const report = {
  action: input.action,
  actor: input.actor,
  errors: [],
  requests: [],
};
page.on("pageerror", (e) => report.errors.push(String(e)));
page.on("response", (r) => {
  if (new URL(r.url()).pathname.startsWith("/v1/"))
    report.requests.push({
      path: new URL(r.url()).pathname,
      status: r.status(),
      timing: r.request().timing(),
    });
  if (/\/(identity|capabilities)$/.test(new URL(r.url()).pathname))
    void r.json().then(body => report.requests.push({path:new URL(r.url()).pathname, body})).catch(() => {});
});
try {
  await page.goto(
    input.baseUrl +
      (input.narrative ? "/approvals#new" : "/approvals#personnel"),
  );
  await page.locator("#credential").fill(input.actor);
  await page.getByRole("button", { name: "进入工作台", exact: true }).click();
  if (input.narrative) {
    const text =
      input.mode === "role_change"
        ? "本人申请转岗，请两侧部门核对职责交接与新增权限"
        : "本人申请离职交接，请核对仓库与工单接收人";
    await page.locator("#request-message").fill(text);
    const response = page.waitForResponse(
      (r) =>
        r.request().method() === "POST" &&
        r.url().endsWith("/v1/plans/preview"),
    );
    await page
      .getByRole("button", { name: "生成办事计划", exact: true })
      .click();
    const routed = await response;
    expect(routed.status()).toBe(200);
    report.narrative = await routed.json();
    expect(report.narrative.business_type).toBe(input.mode || "offboarding");
    await page
      .getByRole("link", {
        name: input.mode === "role_change" ? "办理转岗调权" : "办理离职交接",
        exact: true,
      })
      .click();
    await expect(page.getByRole("combobox", { name: /^业务/ })).toHaveValue(
      input.mode || "offboarding",
    );
    await expect(page.getByLabel("人员 ID", { exact: true })).toHaveValue(
      "emp",
    );
    await expect(page.getByLabel("事由", { exact: true })).toHaveValue("");
    await page
      .getByRole("button", { name: "确认将描述作为本次申请事由", exact: true })
      .click();
    await expect(page.getByLabel("事由", { exact: true })).toHaveValue(text);
  }
  await expect(page.locator(".personnel-workspace")).toBeVisible();
  if (input.action === "submit" || input.action === "correct") {
    if (input.action === "correct") {
      await page
        .locator(".personnel-row")
        .filter({ hasText: "emp" })
        .first()
        .click();
      await page
        .getByRole("button", { name: "补充并重新确认", exact: true })
        .click();
    }
    if (input.mode === "role_change") {
      await page
        .getByRole("combobox", { name: /^业务/ })
        .selectOption("role_change");
      await page
        .getByLabel("目标部门", { exact: true })
        .fill(input.department || "back");
      await page
        .getByLabel("目标岗位", { exact: true })
        .fill("destination_engineer");
    }
    await page.getByLabel("人员 ID", { exact: true }).fill("emp");
    await page.locator('input[type="datetime-local"]').fill(input.effective);
    await page
      .locator(".personnel-workspace textarea")
      .fill(
        input.mode === "role_change"
          ? "本人申请转岗，请两侧部门核对职责交接与新增权限"
          : "本人申请离职交接，请核对仓库与工单接收人",
      );
    const response = page.waitForResponse(
      (r) =>
        r.request().method() === "POST" &&
        new URL(r.url()).pathname === "/v1/personnel/requests",
    );
    await page.getByRole("button", { name: "核对申请与办理范围" }).click();
    await expect(
      page.getByRole("region", { name: "人员申请确认" }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "确认预览并授权受限自动办理" })
      .click();
    const r = await response;
    expect(r.status()).toBe(200);
    report.submission = await r.json();
    await expect(page.locator(".personnel-detail")).toContainText(
      "等待 HR 确认",
    );
  } else {
    await page
      .locator(".personnel-row")
      .filter({ hasText: "emp" })
      .first()
      .click();
    await expect(page.locator(".personnel-detail")).toBeVisible();
    if (input.action === "scope_late") {
      await expect(
        page.getByRole("button", { name: "HR 确认人员与生效时间" }),
      ).toBeVisible();
      report.beforeRevocation = await page
        .locator(".personnel-detail")
        .innerText();
      await writeFile(input.armedFile, "visible");
      await expect(page.locator(".personnel-detail")).toHaveCount(0, {
        timeout: 40000,
      });
      await expect(
        page.getByRole("button", { name: "HR 确认人员与生效时间" }),
      ).toHaveCount(0);
      await writeFile(input.clearedFile, "scope-cleared");
      await expect
        .poll(
          async () => {
            try {
              await readFile(input.sentFile);
              return true;
            } catch {
              return false;
            }
          },
          { timeout: 30000 },
        )
        .toBe(true);
      // Wait for the actual retained HTTP response to finish in the browser,
      // then allow a further real polling cycle to prove it cannot reattach.
      await page.waitForTimeout(3500);
      await expect(page.locator(".personnel-detail")).toHaveCount(0);
      await expect(page.locator(".personnel-row")).toHaveCount(0);
      await expect(page.locator("#credential")).toHaveCount(0);
      report.scopeClearedAfterLateResponse = true;
    } else if (input.action === "return_correction") {
      await page.getByText("退回补充资料", { exact: true }).click();
      await page
        .getByLabel("退回原因", { exact: true })
        .fill("请重新核对生效时间与变动事由");
      await page
        .getByLabel("需补充字段（逗号分隔）", { exact: true })
        .fill("text,proposed_effective_at");
      const pending = page.waitForResponse(
        (r) =>
          r.request().method() === "POST" &&
          r.url().endsWith("/return-for-correction"),
      );
      await page
        .getByRole("button", { name: "记录退回并停止旧授权", exact: true })
        .click();
      const response = await pending;
      expect(response.status(), await response.text()).toBe(200);
      report.correction = (await response.json()).correction;
    } else if (input.action === "confirm") {
      await page.getByLabel("生效时间 (Asia/Shanghai)", { exact: true }).fill(input.effective);
      await page.getByRole("button", { name: "HR 确认人员与生效时间" }).click();
      await expect(page.locator('[role="alert"]')).toHaveCount(0);
    } else if (input.action === "assign") {
      const labels = page
        .getByRole("form", { name: "交接接收人分配" })
        .locator("label");
      expect(await labels.count()).toBe(input.recipientCount ?? 2);
      for (const label of await labels.all()) {
        await label
          .locator("input")
          .fill(
            input.receiver ||
              ((await label.innerText()).startsWith("code/")
                ? "code-2"
                : "ticket-2"),
          );
      }
      const response = page.waitForResponse(
        (r) =>
          r.request().method() === "PUT" && r.url().endsWith("/recipients"),
      );
      await page.getByRole("button", { name: "保存交接接收人" }).click();
      expect((await response).status()).toBe(200);
    } else if (input.action === "accept") {
      const buttons = page.getByRole("button", {
        name: "确认接收",
        exact: true,
      });
      expect(await buttons.count()).toBe(input.recipientCount ?? 2);
      for (const button of await buttons.all()) {
        const response = page.waitForResponse(
          (r) =>
            r.request().method() === "POST" && r.url().endsWith("/acceptance"),
        );
        await button.click();
        expect((await response).status()).toBe(200);
      }
    } else if (input.action === "department") {
      const response = page.waitForResponse(
        (r) =>
          r.request().method() === "POST" &&
          r.url().endsWith("/department-review/" + input.side),
      );
      await page
        .getByRole("button", {
          name:
            input.side === "source"
              ? "确认源部门交接与撤权范围"
              : "确认目标岗位与新增权限范围",
          exact: true,
        })
        .click();
      expect((await response).status()).toBe(200);
    } else if (input.action === "recovery") {
      const response = page.waitForResponse(
        (r) => r.request().method() === "POST" && r.url().endsWith("/recovery"),
      );
      await page
        .getByRole("button", { name: "对账并申请最小差异恢复", exact: true })
        .click();
      const r = await response;
      expect(r.status()).toBe(200);
      report.recovery = await r.json();
    } else if (input.action === "review") {
      const response = page.waitForResponse(
        (r) =>
          r.request().method() === "POST" &&
          r.url().endsWith("/handover-review"),
      );
      await page
        .getByRole("button", { name: "确认交接清单与差异恢复策略" })
        .click();
      expect((await response).status()).toBe(200);
    }
    if (input.expectedText)
      await expect(page.locator(".personnel-detail")).toContainText(
        input.expectedText,
      );
  }
  if (input.refresh) {
    await page.reload();
    await page.locator("#credential").fill(input.actor);
    await page.getByRole("button", { name: "进入工作台", exact: true }).click();
    await page
      .locator(".personnel-row")
      .filter({ hasText: "emp" })
      .first()
      .click();
    await expect(page.locator(".personnel-detail")).toContainText(
      input.expectedText,
    );
  }
  expect(report.errors).toEqual([]);
  if (input.handoverBasis) {
    const inventory = page.getByRole("region", { name: "四系统盘点完整性" });
    await expect(inventory).toContainText("账号与邮箱");
    await expect(inventory).toContainText("软件席位与订阅");
    await expect(inventory.locator("details[open]")).toHaveCount(0);
    const table = page.locator(".personnel-detail table").last();
    await expect(table).toContainText("仓库负责人");
    await expect(table).toContainText("工单接收人");
    await expect(table).toContainText(input.handoverBasis);
    await expect(table).toContainText("→");
  }
  if (input.contactsRevoked !== undefined) {
    const contacts = page.getByRole("region", { name: "当前可联系处理人" });
    const pending = page
      .locator(".personnel-detail tbody tr")
      .filter({ hasText: "订阅待单独处置" });
    if (input.contactsRevoked) {
      await expect(contacts).toContainText("待配置或指派合格处理人");
      await expect(contacts).not.toContainText("可联系处理人：hr");
      await expect(pending).toContainText("待指派合格处理人");
      await expect(pending).not.toContainText("可联系处理人：hr");
    } else {
      await expect(contacts).toContainText("可联系处理人：hr");
      await expect(pending).toContainText("可联系处理人：hr");
    }
  }
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  report.text = await page.locator(".personnel-workspace").innerText();
  await page.screenshot({
    path: path.join(input.output, "page.png"),
    fullPage: true,
  });
  report.result = "passed";
} catch (e) {
  report.result = "failed";
  report.failure = String(e);
  report.text = await page
    .locator("body")
    .innerText()
    .catch(() => "");
  await page.screenshot({
    path: path.join(input.output, "failure.png"),
    fullPage: true,
  });
  throw e;
} finally {
  report.url = page.url();
  await writeFile(
    path.join(input.output, "browser.json"),
    JSON.stringify(report, null, 2),
  );
  await browser.close();
}
