// Actual Edge + API. No business response interception. Synthetic fixture tokens only.
import { createRequire } from "node:module";
import { mkdir, writeFile, readFile } from "node:fs/promises";
import path from "node:path";
const require = createRequire(path.resolve("apps/web/package.json"));
const { chromium, expect } = require("@playwright/test");
const config = JSON.parse(process.env.CASEFLOW_D1_BROWSER);
await mkdir(config.output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const report = { result: "running", roles: [], requests: [], errors: [] };
try {
  for (const actor of ["emp", "lead", "hr", "finance", "security"]) {
    const context = await browser.newContext({
      viewport: { width: 1440, height: 1000 },
    });
    const page = await context.newPage();
    page.on("pageerror", (error) => report.errors.push(String(error)));
    page.on("response", (response) => {
      const u = new URL(response.url());
      if (u.pathname.startsWith("/v1/"))
        report.requests.push({
          actor,
          path: u.pathname,
          status: response.status(),
          method: response.request().method(),
        });
    });
    const credentials = new Set();
    page.on("request", (request) => {
      if (new URL(request.url()).pathname.startsWith("/v1/"))
        credentials.add(request.headers().authorization);
    });
    const login = async () => {
      await page.locator("#credential").fill(actor);
      await page.locator(".login-submit").click();
      await expect(
        page.locator(".interface-switch button").first(),
      ).toBeEnabled();
    };
    await page.goto(config.baseUrl + "/approvals");
    await login();
    expect(new URL(page.url()).hash).toBe(
      actor === "emp" ? "#/assistant" : "#/workspace/home",
    );
    if (actor === "finance")
      await expect(
        page.getByRole("heading", { name: "财务职责", exact: true }),
      ).toBeVisible();
    for (const mobile of [false, true]) {
      await page.setViewportSize({
        width: mobile ? 390 : 1440,
        height: mobile ? 844 : 1000,
      });
      for (const [index, view] of [
        [0, "assistant"],
        [1, "workspace"],
      ]) {
        await page.locator(".interface-switch button").nth(index).click();
        await expect(
          page.locator(".interface-switch button").nth(index),
        ).toHaveAttribute("aria-pressed", "true");
        await expect(
          page.locator(".interface-switch button").first(),
        ).toBeEnabled();
        if (view === "assistant")
          await expect(page.getByLabel("活动区")).toContainText(
            "尚无助手查证活动",
          );
        // r5 (2026-11-11): the switch lives in the sidebar and the top bar exists only in
        // the workspace view. The switch must be fully inside the sidebar, and the content
        // must sit beside the sidebar (desktop) or below it (mobile), never underneath.
        const geometry = await page.evaluate(() => {
          const rect = (selector) =>
            document.querySelector(selector)?.getBoundingClientRect();
          const sidebar = rect(".app-sidebar");
          const content = rect("#main-content");
          const toggle = rect(".app-sidebar .interface-switch");
          const header = rect(".app-topbar");
          return {
            switchInSidebar:
              !!toggle &&
              toggle.width > 0 &&
              toggle.height > 0 &&
              toggle.top >= sidebar.top &&
              toggle.bottom <= sidebar.bottom,
            contentClear:
              content.left + 1 >= sidebar.right ||
              content.top + 1 >= sidebar.bottom,
            header: header ? header.bottom : null,
            content: content.top,
          };
        });
        expect(geometry.switchInSidebar).toBe(true);
        expect(geometry.contentClear).toBe(true);
        expect(geometry.header === null).toBe(view === "assistant");
        if (geometry.header !== null)
          expect(geometry.content).toBeGreaterThanOrEqual(geometry.header);
        await page.screenshot({
          path: path.join(
            config.output,
            `${actor}-${mobile ? "mobile" : "desktop"}-${view}.png`,
          ),
          fullPage: true,
        });
        expect(
          await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
          ),
        ).toBe(true);
      }
    }
    expect(
      report.requests.filter(
        (r) => r.actor === actor && r.path === "/v1/onboarding/personnel",
      ),
    ).toHaveLength(0);
    expect(credentials.size).toBe(1);
    expect([...credentials][0]).toBe("Bearer " + actor);
    if (actor === "emp") {
      await page.evaluate((id) => {
        location.hash = "request/" + id;
      }, config.requestId);
      await expect(page.locator(".detail-page")).toBeVisible();
      expect(new URL(page.url()).hash).toBe(
        "#/workspace/requests/" + config.requestId,
      );
      await page.reload();
      await login();
      await expect(page.locator(".detail-page")).toBeVisible();
      await page.evaluate((id) => {
        location.hash = "/workspace/personnel/" + id;
      }, config.personnelId);
      await expect(page.locator(".personnel-workspace")).toBeVisible();
      await expect
        .poll(() =>
          report.requests.some(
            (r) =>
              r.actor === actor &&
              r.path === "/v1/personnel/requests/" + config.personnelId &&
              r.status === 200,
          ),
        )
        .toBe(true);
      await page.reload();
      await login();
      expect(new URL(page.url()).hash).toBe(
        "#/workspace/personnel/" + config.personnelId,
      );
      await page.evaluate((id) => {
        location.hash = "/workspace/requests/" + id;
      }, config.forbiddenId);
      await expect(
        page.getByRole("heading", { name: "无法打开申请详情" }),
      ).toBeVisible();
      expect(
        report.requests.some(
          (r) =>
            r.actor === actor &&
            r.path.endsWith(config.forbiddenId) &&
            [403, 404].includes(r.status),
        ),
      ).toBe(true);
      report.cross_department_denied = true;
    }
    // Deep link, refresh/relogin, back and forward retain a read-only location.
    await page.evaluate(() => {
      location.hash = "/workspace/requests";
    });
    await expect(
      page.getByRole("heading", { name: "我的申请", exact: true }),
    ).toBeVisible();
    await page.reload();
    await login();
    expect(new URL(page.url()).hash).toBe("#/workspace/requests");
    await page.locator(".interface-switch button").first().click();
    await expect(page.getByLabel("会话区")).toBeVisible();
    await page.goBack();
    await expect(
      page.getByRole("heading", { name: "我的申请", exact: true }),
    ).toBeVisible();
    await page.goForward();
    await expect(page.getByLabel("会话区")).toBeVisible();
    if (actor === "finance") {
      await page.evaluate(() => {
        location.hash = "new";
      });
      await expect(
        page.getByRole("heading", { name: "当前账号暂不能发起入职申请" }),
      ).toBeVisible();
      expect(
        report.requests.filter(
          (r) => r.actor === actor && r.path === "/v1/onboarding/personnel",
        ),
      ).toHaveLength(0);
      const denied = await page.evaluate(async () => {
        const r = await fetch("/v1/onboarding/personnel", {
          headers: { Authorization: "Bearer finance" },
        });
        return { status: r.status, body: await r.json() };
      });
      expect(denied.status).toBe(403);
      expect(denied.body.detail).toBe("onboarding_lead_relationship_required");
      report.finance_direct_denial = denied;
      await page.screenshot({
        path: path.join(config.output, "finance-forbidden.png"),
        fullPage: true,
      });
      // Actual supplier catalog/account reads through the existing procurement page.
      await page.evaluate(() => {
        location.hash = "procurement";
      });
      await expect(
        page.getByRole("heading", { name: "账户与真实分页流水" }),
      ).toBeVisible();
      await page.screenshot({
        path: path.join(config.output, "finance-procurement.png"),
        fullPage: true,
      });
    }
    await page.evaluate(() => {
      location.hash =
        "/workspace/requests/00000000-0000-0000-0000-000000000000";
    });
    await expect(
      page.getByRole("heading", { name: "无法打开申请详情" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "退出", exact: true }).click();
    expect(new URL(page.url()).hash).toBe("");
    const storage = await page.evaluate(() => Object.entries(localStorage));
    expect(
      storage.every(
        ([k, v]) =>
          k.startsWith("caseflow:view:v1:") &&
          ["assistant", "workspace"].includes(v),
      ),
    ).toBe(true);
    await page.locator("#credential").fill(actor === "emp" ? "finance" : "emp");
    await page.locator(".login-submit").click();
    await expect(
      page.locator(".interface-switch button").first(),
    ).toBeEnabled();
    expect(new URL(page.url()).hash).toBe(
      actor === "emp" ? "#/workspace/home" : "#/assistant",
    );
    if (actor === "security") {
      await writeFile(
        path.join(config.output, "revoke-request.json"),
        JSON.stringify({ actor: "emp" }),
      );
      await expect
        .poll(async () => {
          try {
            return JSON.parse(
              await readFile(path.join(config.output, "revoked.json"), "utf8"),
            ).revoked;
          } catch {
            return false;
          }
        })
        .toBe(true);
      await page.evaluate(() =>
        document.dispatchEvent(new Event("visibilitychange")),
      );
      await expect(page.locator("#credential")).toBeVisible();
      await expect(page.locator(".assistant-shell")).toHaveCount(0);
      await page.screenshot({
        path: path.join(config.output, "revoked-return-to-page.png"),
        fullPage: true,
      });
      report.revoked_on_return = true;
    }
    report.roles.push({
      actor,
      result: "passed",
      desktop: true,
      mobile: true,
      same_identity: true,
      refresh: true,
      history: true,
      account_isolation: true,
    });
    await context.close();
  }
  expect(report.errors).toEqual([]);
  report.result = "passed";
} catch (error) {
  report.result = "failed";
  report.failure = String(error);
  throw error;
} finally {
  await writeFile(
    path.join(config.output, "network-and-result.json"),
    JSON.stringify(report, null, 2),
  );
  await browser.close();
}
