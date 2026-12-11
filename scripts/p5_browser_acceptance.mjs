// Actual same-origin CaseFlow UI. No route interception or response fixtures.
import { createRequire } from "node:module";
import { access, mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "apps/web/package.json"));
const { chromium, expect } = require("@playwright/test");
const input = JSON.parse(process.env.CASEFLOW_P5_BROWSER);
await mkdir(input.output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const page = await browser.newPage({
  viewport: { width: input.mobile ? 390 : 1440, height: 1080 },
});
page.setDefaultTimeout(30_000);
const requests = [];
const errors = [];
page.on("pageerror", (error) => errors.push(String(error)));
page.on("response", (response) => {
  if (response.url().includes("/v1/"))
    requests.push({
      method: response.request().method(),
      path: new URL(response.url()).pathname,
      status: response.status(),
    });
  if (
    response.request().method() === "POST" &&
    new URL(response.url()).pathname === "/v1/plans/preview"
  ) {
    response
      .json()
      .then((body) => {
        report.previewResponse = body;
      })
      .catch(() => {});
  }
});
const report = { action: input.action, actor: input.actor, requests, errors };

async function login() {
  await expect(page.locator("#credential")).toBeVisible();
  await page.locator("#credential").fill(input.actor);
  await page.getByRole("button", { name: "进入工作台", exact: true }).click();
  await expect(page.locator("#credential")).toHaveCount(0);
}

// r5 (2026-11-11): “发起申请” is part of the workspace sidebar, and an employee lands
// in the assistant view, so switch to the workspace before using it.
async function openCreate() {
  const workspace = page.locator(".interface-switch button").nth(1);
  if ((await workspace.getAttribute("aria-pressed")) !== "true")
    await workspace.click();
  await page.locator(".sidebar-create").click();
}

async function detail() {
  await expect(page.locator("article.detail-page")).toBeVisible();
  await expect(page.getByRole("heading", { name: /阶段审批/ })).toBeVisible();
  await expect(page.getByRole("region", { name: "业务时间线" })).toBeVisible();
  if (input.statusText)
    await expect(
      page.locator(".detail-page > .page-heading .badge"),
    ).toHaveText(input.statusText);
  if (input.statusText === "已完成") {
    const historical = page.locator('details[aria-label="提交时预演记录"]');
    if (await historical.count()) {
      await expect(historical).not.toHaveAttribute("open", "");
      await expect(
        historical.getByText(/仅预演：尚未创建业务资源/),
      ).toBeHidden();
    }
    report.historicalPreviewSeparated = true;
  }
  if (input.gateText)
    await expect(page.locator(".stage-gates > h3")).toContainText(
      input.gateText,
    );
  if (input.bodyText)
    await expect(page.locator("body")).toContainText(input.bodyText);
  if (input.businessChanges) {
    const disclosure = page.locator("summary", {
      hasText: "查看操作明细、预演与制度依据",
    });
    if ((await disclosure.locator("..").getAttribute("open")) === null)
      await disclosure.click();
    const changes = page.getByRole("region", { name: "业务前后变化" });
    await expect(changes).toBeVisible();
    for (const value of input.businessChanges)
      await expect(changes).toContainText(value);
  }
  const timeline = page.getByRole("region", { name: "业务时间线" });
  await expect(timeline.locator("li").first()).toBeVisible();
  return {
    status: await page
      .locator(".detail-page > .page-heading .badge")
      .innerText(),
    gates: await page.locator(".stage-gates").innerText(),
    timeline: await timeline.innerText(),
    text: await page.locator(".detail-page").innerText(),
  };
}

try {
  const hash = input.requestId ? `#request/${input.requestId}` : "";
  await page.goto(input.baseUrl + "/approvals" + hash);
  await login();
  if (input.action === "submit" || input.action === "correct") {
    if (input.action === "correct") {
      await detail();
      await page
        .getByRole("button", { name: "补充并重新确认", exact: true })
        .click();
    }
    if (input.useMemory) {
      await page.getByRole("button", { name: "个人设置", exact: true }).click();
      const memory = page.locator(".memory-panel");
      await memory.getByRole("checkbox", { name: "使用我的长期偏好" }).check();
      await memory.locator("summary", { hasText: "会话记忆" }).click();
      const created = page.waitForResponse(
        (r) =>
          r.request().method() === "POST" &&
          new URL(r.url()).pathname === "/v1/memory/sessions",
      );
      await memory
        .getByRole("button", { name: "创建会话", exact: true })
        .click();
      const response = await created;
      expect(response.status()).toBe(200);
      report.memorySession = await response.json();
      const sessionChoice = memory.getByRole("checkbox", {
        name: /使用当前会话/,
      });
      await expect(sessionChoice).toBeEnabled();
      await sessionChoice.check();
      await openCreate();
    }
    if (input.mode === "form") {
      if (input.action !== "correct") {
        if (!await page.getByRole("button", { name: "使用表单填写" }).count())
          await openCreate();
        await page.getByRole("button", { name: "使用表单填写" }).click();
      }
      await page
        .locator(".request-form .personnel-option input[type=checkbox]")
        .first()
        .check();
      const next = page.getByRole("button", { name: "核对人员", exact: true });
      await expect(next).toBeEnabled();
      await next.click();
      await expect(page.locator(".request-form")).toContainText("HR 确认人");
      if (input.purchase || input.demandRequestId) {
        await page
          .getByRole("checkbox", { name: "入职附带软件采购", exact: true })
          .check();
        if (input.demandRequestId) {
          await page
            .getByLabel("已批准整单入职采购申请编号（选填）")
            .fill(input.demandRequestId);
        } else {
          await page
            .getByLabel("采购用途", { exact: true })
            .fill(input.purchase.purpose);
          await page
            .getByLabel("所需商品（每项一席）")
            .selectOption(input.purchase.items);
          await page
            .getByRole("button", { name: "获取入职采购报价", exact: true })
            .click();
          await expect(page.locator(".onboarding-purchase")).toContainText(
            `${input.purchase.total} 分`,
          );
        }
      }
      const continueButton = page.getByRole("button", {
        name: "继续预览计划",
        exact: true,
      });
      await expect(continueButton).toBeEnabled();
      await continueButton.click();
      const generate = page
        .getByRole("button", { name: "生成服务端计划", exact: true })
        .first();
      await expect(generate).toBeEnabled();
      await generate.click();
      await expect(page.getByLabel("人事与计划依据")).toContainText(
        "Asia/Shanghai",
        { timeout: 45_000 },
      );
      await page.getByRole("checkbox", { name: /我确认此服务端计划/ }).check();
    } else {
      if (input.action === "submit" && !input.useMemory) await openCreate();
      await page
        .locator(".personnel-picker input[type=checkbox]:visible")
        .first()
        .check();
      await page
        .locator("#request-message")
        .fill("请按人事确认与岗位模板办理我的入职环境。");
      const generate = page.getByRole("button", {
        name: "生成办事计划",
        exact: true,
      });
      await expect(generate).toBeEnabled();
      await generate.click();
      await expect(page.getByLabel("人事与模板依据")).toContainText(
        "Asia/Shanghai",
        { timeout: 45_000 },
      );
      await page
        .getByRole("checkbox", { name: /确认此计划：主管批准普通权限/ })
        .check();
    }
    const response = page.waitForResponse(
      (r) =>
        r.request().method() === "POST" &&
        new URL(r.url()).pathname === "/v1/approval-requests",
    );
    await page
      .getByRole("button", { name: "确认计划并提交审批", exact: true })
      .click();
    const submitted = await response;
    report.submissionResponse = await submitted.json();
    expect(submitted.status(), JSON.stringify(report.submissionResponse)).toBe(
      200,
    );
    report.submission = report.submissionResponse;
    report.submittedInput = submitted.request().postDataJSON();
    await expect(page).toHaveURL(
      new RegExp(`#/workspace/requests/${report.submission.id}$`),
    );
    report.beforeRefresh = await detail();
  } else if (input.action === "return_correction") {
    await detail();
    await page.getByText("退回补充资料", { exact: true }).click();
    await page
      .getByLabel("退回原因", { exact: true })
      .fill("请核对人事记录并补充用途");
    await page
      .getByLabel("需补充字段（逗号分隔）", { exact: true })
      .fill("text");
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
  } else if (["approve", "reject"].includes(input.action)) {
    report.beforeApproval = await detail();
    await page.locator(".action-panel textarea").fill("P5 真实页面审批验收");
    report.approvalAttempts = [];
    for (let attempt = 0; attempt < 10; attempt++) {
      const response = page.waitForResponse(
        (r) => r.request().method() === "POST" && r.url().endsWith("/decision"),
      );
      await page
        .getByRole("button", {
          name: input.action === "reject" ? "拒绝并记录理由" : /批准计划|主管业务确认|本关资源批准|财务付款批准|安全授权批准|HR 人事确认|职责交接确认|权限回收确认|源岗位权限处理确认|目标部门新增权限确认|席位解绑确认|账号停用确认|最小差异恢复确认/,
          exact: true,
        })
        .click();
      const approved = await response;
      const body = await approved.json();
      report.approvalAttempts.push({
        status: approved.status(),
        detail: body.detail,
      });
      if (
        approved.status() === 409 &&
        body.detail === "approval_busy_retry" &&
        attempt < 9
      ) {
        await expect(page.getByRole("alert")).toContainText("该申请正在处理");
        await page.waitForTimeout(500);
        await page
          .getByRole("button", { name: "重新读取进度", exact: true })
          .click();
        await expect(page.getByRole("alert")).toHaveCount(0);
        continue;
      }
      expect(approved.status(), JSON.stringify(body)).toBe(200);
      report.approval = body;
      break;
    }
  } else if (input.action === "cancel") {
    await detail();
    const cancel = page.getByRole("button", {
      name: "取消后续办理",
      exact: true,
    });
    await expect(cancel).toBeDisabled();
    await page
      .getByLabel("取消原因", { exact: true })
      .fill("P8页面取消不再办理");
    const pending = page.waitForResponse(
      (r) =>
        r.request().method() === "POST" && r.url().endsWith("/cancellation"),
    );
    await cancel.click();
    const response = await pending;
    expect(response.status(), await response.text()).toBe(200);
    report.cancellation = await response.json();
    await expect(
      page.locator(".detail-page > .page-heading .badge"),
    ).toHaveText("已取消后续办理");
  } else if (input.action === "manual_resolve") {
    report.beforeResolution = await detail();
    const panel = page.getByRole("region", { name: "异常对账与结案" });
    const inspect = panel.getByRole("button", {
      name: "核对供应方实际结果",
      exact: true,
    });
    await expect(inspect).toBeVisible();
    await expect(inspect).toBeEnabled();
    const inspected = page.waitForResponse(
      (r) => r.request().method() === "POST" && r.url().endsWith("/reconcile"),
    );
    await inspect.click();
    const response = await inspected;
    expect(response.status(), await response.text()).toBe(200);
    report.evidence = await response.json();
    await panel.locator("select").selectOption("accept_observed_state");
    const resolve = panel.getByRole("button", {
      name: "接受当前影响并结案",
      exact: true,
    });
    await expect(resolve).toBeDisabled();
    await panel
      .getByLabel("处理说明（必填）", { exact: true })
      .fill("保留原失败与成功收据，已核对当前影响由安全负责人跟进");
    const pending = page.waitForResponse(
      (r) => r.request().method() === "POST" && r.url().endsWith("/resolve"),
    );
    await resolve.click();
    const resolved = await pending;
    expect(resolved.status(), await resolved.text()).toBe(200);
    report.resolution = await resolved.json();
    await expect(panel).toContainText("已人工结案");
    await expect(
      page.locator(".detail-page > .page-heading .badge"),
    ).toHaveText("申请被拦截");
  } else if (input.action === "revoked_session") {
    report.beforeRefresh = await detail();
    await writeFile(input.readyFile, "visible");
    await expect
      .poll(
        async () => {
          try {
            await access(input.revokedFile);
            return true;
          } catch {
            return false;
          }
        },
        { timeout: 30000 },
      )
      .toBe(true);
    await expect(page.locator("#credential")).toBeVisible({ timeout: 30000 });
    await expect(page.locator("article.detail-page")).toHaveCount(0);
    await expect(page.getByRole("region", { name: "业务时间线" })).toHaveCount(
      0,
    );
    await expect(
      page.getByRole("button", { name: "批准计划", exact: true }),
    ).toHaveCount(0);
    expect(await page.locator("body").innerText()).not.toContain(
      input.requestId,
    );
    report.sessionCleared = true;
  } else if (input.action === "offline_resume") {
    report.beforeRefresh = await detail();
    await page.context().setOffline(true);
    await page
      .getByRole("button", { name: "重新读取进度", exact: true })
      .click();
    await expect(page.getByRole("alert").first()).toContainText(/网络|连接/);
    await page.context().setOffline(false);
    await page
      .getByRole("button", { name: "重新读取进度", exact: true })
      .click();
    await expect(page.locator("article.detail-page")).toBeVisible();
    report.afterRefresh = await detail();
    await page.reload();
    await login();
    report.afterRelogin = await detail();
  } else {
    report.beforeRefresh = await detail();
    await page.reload();
    await login();
    report.afterRefresh = await detail();
  }
  await page.screenshot({
    path: path.join(input.output, "page.png"),
    fullPage: true,
  });
  expect(errors).toEqual([]);
  report.result = "passed";
} catch (error) {
  report.result = "failed";
  report.failure = String(error);
  report.text = await page
    .locator("body")
    .innerText()
    .catch(() => "");
  await page.screenshot({
    path: path.join(input.output, "failure.png"),
    fullPage: true,
  });
  throw error;
} finally {
  await writeFile(
    path.join(input.output, "browser.json"),
    JSON.stringify(report, null, 2) + "\n",
  );
  await browser.close();
}
