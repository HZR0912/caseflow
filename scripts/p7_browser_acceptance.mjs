// Real Edge page and real HTTP APIs. No route interception or response replacement.
import { createRequire } from "node:module";
import { mkdir, writeFile, access, readFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "apps/web/package.json"));
const { chromium, expect } = require("@playwright/test");
const input = JSON.parse(process.env.CASEFLOW_P7_BROWSER);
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
  result: "running",
  action: input.action,
  requests: [],
  errors: [],
};
const sentSubmissions = [];
async function paymentCheckpoint() {
  await writeFile(path.join(input.output, "network-and-result.json"), JSON.stringify(report, null, 2));
  const original = page.viewportSize();
  try {
    for (const [name, width, height] of [["desktop", 1440, 1080], ["mobile", 390, 844]]) {
      await page.setViewportSize({width, height});
      await page.screenshot({path: path.join(input.output, name + ".png"), fullPage: true});
    }
  } finally {
    await page.setViewportSize(original);
  }
}
let leadPage;

function observe(target) {
  target.on("pageerror", (error) => report.errors.push(String(error)));
  target.on("request", (request) => {
    const url = new URL(request.url());
    if (
      request.method() === "POST" &&
      url.pathname === "/v1/procurement/requests"
    ) {
      sentSubmissions.push({
        idempotency_key: request.headers()["idempotency-key"],
        confirmation_sha256: createHash("sha256")
          .update(request.postDataBuffer() || Buffer.alloc(0))
          .digest("hex"),
      });
    }
  });
  target.on("response", async (response) => {
    const url = new URL(response.url());
    if (!url.pathname.startsWith("/v1/")) return;
    const request = response.request();
    const row = {
      method: request.method(),
      path: url.pathname,
      status: response.status(),
    };
    if (
      request.method() === "POST" &&
      url.pathname === "/v1/procurement/requests"
    ) {
      row.idempotency_key = request.headers()["idempotency-key"];
      row.confirmation_sha256 = createHash("sha256")
        .update(request.postDataBuffer() || Buffer.alloc(0))
        .digest("hex");
    }
    if (url.pathname.endsWith("/revise") || url.pathname.endsWith("/refunds")) {
      const payload = request.postDataJSON() || {};
      row.idempotency_key = request.headers()["idempotency-key"];
      row.amount_cents = payload.amount_cents;
      row.reason = payload.reason;
      row.expected_total_cents = payload.expected_total_cents;
      row.lines = payload.lines?.map(
        ({ item_id, quantity, assignee_ids, reuse_order_id }) => ({
          item_id,
          quantity,
          assignee_ids,
          reuse_order_id,
        }),
      );
    }
    report.requests.push(row);
    if (url.pathname === '/v1/approval-requests/identity' || url.pathname === '/v1/workspace/capabilities') {
      try { row.authority = await response.json(); } catch { row.authorityUnreadable = true; }
    }
  });
}

async function login(target, actor) {
  const narrative = input.narrative && input.action === "submit";
  await target.goto(
    input.baseUrl + (narrative ? "/approvals#new" : "/approvals#procurement"),
  );
  await target.locator("#credential").fill(actor);
  await target.getByRole("button", { name: "进入工作台", exact: true }).click();
  if (narrative) {
    const text = "采购软件席位，" + input.purpose;
    await target.locator("#request-message").fill(text);
    const pending = target.waitForResponse(
      (r) =>
        r.request().method() === "POST" &&
        r.url().endsWith("/v1/plans/preview"),
    );
    await target
      .getByRole("button", { name: "生成办事计划", exact: true })
      .click();
    const response = await pending;
    expect(response.status()).toBe(200);
    report.narrative = await response.json();
    expect(report.narrative.business_type).toBe("procurement");
    await target
      .getByRole("link", { name: "核对采购需求并取得可信报价", exact: true })
      .click();
    await expect(target.getByLabel("用途", { exact: true })).toHaveValue("");
    await target
      .getByRole("button", { name: "确认将描述作为采购用途", exact: true })
      .click();
    await expect(target.getByLabel("用途", { exact: true })).toHaveValue(
      report.narrative.draft.purpose,
    );
  }
  const panel = target.locator(".procurement-panel");
  await expect(
    panel.getByRole("heading", { name: "软件采购", exact: true }),
  ).toBeVisible();
  await expect(panel.locator("table").first().locator("tbody tr")).toHaveCount(
    5,
  );
  return panel;
}

function taskButton(panel, purpose, status) {
  let button = panel.getByRole("button").filter({ hasText: purpose });
  if (status) button = button.filter({ hasText: statusText(status) });
  return button.first();
}

function statusText(status) {
  return (
    {
      awaiting_approval: "待审批",
      blocked: "申请被拦截",
      delivered: "交付已完成",
      purchased_unassigned: "已购未分配，需处理席位交付",
    }[status] || status
  );
}

async function openTask(target, panel, purpose, status, requestId) {
  const button = taskButton(panel, purpose, status);
  await expect(button).toBeEnabled({ timeout: 80000 });
  await button.click();
  const detail = panel.locator("article");
  await expect(
    detail.getByRole("heading", { name: `申请 ${requestId}`, exact: true }),
  ).toBeVisible();
  return detail;
}

async function approve(target, detail) {
  await detail
    .getByLabel("审批理由", { exact: true })
    .fill("页面核对用途、整单报价和独立批准链");
  for (let attempt = 0; attempt < 15; attempt++) {
    const pending = target.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname.endsWith("/decision"),
    );
    await detail
      .getByRole("button", { name: "批准当前关口", exact: true })
      .click();
    const response = await pending;
    const body = await response.json();
    report.approvalAttempts ??= [];
    report.approvalAttempts.push({
      status: response.status(),
      detail: body.detail,
    });
    if (
      response.status() === 409 &&
      body.detail === "approval_busy_retry" &&
      attempt < 14
    ) {
      await target.waitForTimeout(500);
      continue;
    }
    expect(response.status(), await response.text()).toBe(200);
    return;
  }
}

async function waitForFile(filename) {
  for (let n = 0; n < 600; n++) {
    try {
      await access(filename);
      return;
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
  throw new Error(`timed out waiting for test clock barrier: ${filename}`);
}

observe(page);
try {
  let panel = await login(page, input.actor);
  if (input.action === "submit" || input.action === "submit_replay") {
    await panel.getByLabel("用途", { exact: true }).fill(input.purpose);
    if (input.onboardingPersonIds)
      await panel
        .getByLabel("整单入职人员（选填，多选）")
        .selectOption(input.onboardingPersonIds);
    for (let i = 0; i < input.lines.length; i++) {
      if (i)
        await panel
          .getByRole("button", { name: "增加商品", exact: true })
          .click();
      const line = panel.locator("fieldset").nth(i);
      const data = input.lines[i];
      await line.getByLabel("商品", { exact: true }).selectOption(data.item_id);
      await line
        .getByLabel("数量", { exact: true })
        .fill(String(data.quantity));
      if (data.assignee_ids)
        await line
          .getByLabel("使用人", { exact: true })
          .selectOption(data.assignee_ids);
    }
    await panel
      .getByRole("button", { name: "获取可信报价", exact: true })
      .click();
    await expect(
      panel.getByRole("button", { name: "确认报价并提交", exact: true }),
    ).toBeEnabled();
    let firstBody;
    if (input.expectInitialResponseLoss) {
      const failed = page.waitForEvent(
        "requestfailed",
        (request) =>
          request.method() === "POST" &&
          new URL(request.url()).pathname === "/v1/procurement/requests",
      );
      await panel
        .getByRole("button", { name: "确认报价并提交", exact: true })
        .click();
      await failed;
      if (input.lostResponseFile)
        await writeFile(input.lostResponseFile, "request_failed");
    } else {
      const pending = page.waitForResponse(
        (response) =>
          response.request().method() === "POST" &&
          new URL(response.url()).pathname === "/v1/procurement/requests",
      );
      await panel
        .getByRole("button", { name: "确认报价并提交", exact: true })
        .click();
      const response = await pending;
      expect(response.status(), await response.text()).toBe(200);
      firstBody = await response.json();
      report.submission = {
        id: firstBody.id,
        plan_hash: firstBody.plan_hash,
        gate_ids: firstBody.gates.map((gate) => gate.gate_id),
        total_cents: firstBody.snapshot.procurement.total_cents,
      };
    }
    if (input.action === "submit_replay") {
      await waitForFile(input.continueFile);
      const control = JSON.parse(await readFile(input.continueFile, "utf8"));
      await page.reload();
      panel = await login(page, input.actor);
      const recovery = panel.getByRole("button", {
        name: "恢复原操作",
        exact: true,
      });
      await expect(recovery).toHaveCount(1);
      const replayPending = page.waitForResponse(
        (response) =>
          response.request().method() === "GET" &&
          new URL(response.url()).pathname ===
            "/v1/procurement/attempts/" + sentSubmissions[0].idempotency_key,
      );
      await recovery.click();
      const replayResponse = await replayPending;
      expect(replayResponse.status(), await replayResponse.text()).toBe(200);
      const recovered = await replayResponse.json();
      expect(recovered.id).toBe(control.request_id);
      expect(recovered.status).toBe("succeeded");
      await expect(
        panel.getByRole("heading", {
          name: `申请 ${control.request_id}`,
          exact: true,
        }),
      ).toBeVisible();
      await expect(panel.locator("article")).toContainText("已完成");
      await expect(panel.locator('.notice[role="status"]')).toContainText("服务器当前状态");
      expect(sentSubmissions).toHaveLength(1);
      expect(recovered.plan_hash).toBe(control.plan_hash);
      report.recovery_key = sentSubmissions[0].idempotency_key;
      report.recovery_method = "GET";
      report.submission = {
        id: control.request_id,
        plan_hash: control.plan_hash,
      };
      report.submission_response_lost = input.expectInitialResponseLoss;
      report.sent_submissions = sentSubmissions;
      report.recovered = { id: recovered.id, status: recovered.status };
    }
    if (input.actor === "emp")
      expect(
        report.requests.some(
          (request) => request.path === "/v1/procurement/account",
        ),
      ).toBe(false);
  } else if (input.action === "refund_recovery") {
    const detail = await openTask(
      page,
      panel,
      input.purpose,
      input.parentStatus,
      input.requestId,
    );
    await detail
      .getByLabel("申请退款（整数分）", { exact: true })
      .fill(String(input.amount));
    await detail
      .getByLabel("退款原因", { exact: true })
      .fill(input.refundReason);
    const pending = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname.endsWith("/refunds"),
    );
    await detail
      .getByRole("button", { name: "提交退款审核", exact: true })
      .click();
    const response = await pending;
    expect(response.status(), await response.text()).toBe(200);
    const refund = await response.json();
    report.submission = {
      id: refund.id,
      total_cents: refund.snapshot.procurement.total_cents,
    };

    leadPage = await browser.newPage({
      viewport: { width: 1440, height: 1080 },
    });
    leadPage.setDefaultTimeout(30000);
    observe(leadPage);
    const leadPanel = await login(leadPage, "lead");
    const refundDetail = await openTask(
      leadPage,
      leadPanel,
      input.refundReason,
      "awaiting_approval",
      refund.id,
    );
    await approve(leadPage, refundDetail);

    const financePage = await browser.newPage({
      viewport: { width: 1440, height: 1080 },
    });
    financePage.setDefaultTimeout(30000);
    observe(financePage);
    const financePanel = await login(financePage, "finance");
    const financeDetail = await openTask(
      financePage,
      financePanel,
      input.refundReason,
      "awaiting_approval",
      refund.id,
    );
    await approve(financePage, financeDetail);
    await expect(
      detail.getByLabel("当前申请状态", { exact: true }),
    ).toContainText("已完成", { timeout: 80000 });

    await page.reload();
    panel = await login(page, input.actor);
    const recovery = panel.getByRole("button", {
      name: "恢复原操作",
      exact: true,
    });
    await expect(recovery).toHaveCount(1);
    const replay = page.waitForResponse(
      (response) =>
        response.request().method() === "GET" &&
        new URL(response.url()).pathname.startsWith(
          "/v1/procurement/attempts/",
        ),
    );
    await recovery.click();
    const replayResponse = await replay;
    expect(replayResponse.status(), await replayResponse.text()).toBe(200);
    const recovered = await replayResponse.json();
    expect(recovered.id).toBe(refund.id);
    expect(recovered.status).toBe("succeeded");
    await expect(
      panel.getByRole("heading", { name: `申请 ${refund.id}`, exact: true }),
    ).toBeVisible();
    await expect(panel.locator("article")).toContainText("已完成");
    await expect(panel.locator('.notice[role="status"]')).toContainText("服务器当前状态");
    const calls = report.requests.filter((request) =>
      request.path.endsWith("/refunds"),
    );
    expect(calls).toHaveLength(1);
    expect(calls[0].idempotency_key).toBeTruthy();
    expect(new URL(replayResponse.url()).pathname).toBe(
      "/v1/procurement/attempts/" + calls[0].idempotency_key,
    );
    expect(calls.map((request) => request.status)).toEqual([200]);
    report.recovered = { id: recovered.id, status: recovered.status };
    report.recovery_key = calls[0].idempotency_key;
    report.recovery_method = "GET";
  } else {
    const detail = await openTask(
      page,
      panel,
      input.purpose,
      input.listStatus,
      input.requestId,
    );
    if (input.action === "approve") {
      await approve(page, detail);
    } else if (input.action === "return_correction") {
      await detail.getByText("退回补充资料", { exact: true }).click();
      await detail
        .getByLabel("退回原因", { exact: true })
        .fill(input.correctionReason || "请补充用途和使用人");
      await detail
        .getByLabel("需补充字段（逗号分隔）", { exact: true })
        .fill(input.correctionFields || "purpose,assignee_ids");
      const pending = page.waitForResponse(
        (r) =>
          r.request().method() === "POST" &&
          new URL(r.url()).pathname.endsWith("/return-for-correction"),
      );
      await detail
        .getByRole("button", { name: "记录退回并停止旧授权", exact: true })
        .click();
      const response = await pending;
      expect(response.status(), await response.text()).toBe(200);
      report.correction = (await response.json()).correction;
      await expect(detail).toContainText("退回补正记录");
    } else if (["refund", "correct_refund"].includes(input.action)) {
      if (input.action === "correct_refund") {
        await detail
          .getByRole("button", { name: "补充并重新确认", exact: true })
          .click();
        await expect(
          detail.getByRole("heading", {
            name: `申请 ${input.paymentId}`,
            exact: true,
          }),
        ).toBeVisible();
      }
      await detail
        .getByLabel("申请退款（整数分）", { exact: true })
        .fill(String(input.amount));
      await detail
        .getByLabel("退款原因", { exact: true })
        .fill(input.refundReason);
      const pending = page.waitForResponse(
        (response) =>
          response.request().method() === "POST" &&
          new URL(response.url()).pathname.endsWith("/refunds"),
      );
      await detail
        .getByRole("button", { name: "提交退款审核", exact: true })
        .click();
      const response = await pending;
      expect(response.status(), await response.text()).toBe(200);
      const body = await response.json();
      report.submission = {
        id: body.id,
        plan_hash: body.plan_hash,
        total_cents: body.snapshot.procurement.total_cents,
      };
    } else if (
      input.action.startsWith("revise") ||
      ["correct", "correct_remaining"].includes(input.action)
    ) {
      await detail
        .getByRole("button", {
          name: input.action.startsWith("correct")
            ? "补充并重新确认"
            : "修改并重新报价",
          exact: true,
        })
        .click();
      const line = panel.locator("fieldset").first();
      if (input.action !== "correct_remaining")
        await line.getByLabel("商品", { exact: true }).selectOption(input.legal ? "sandbox-seat" : "ci-seat");
      if (input.action !== "correct_remaining")
        await line.getByLabel("数量", { exact: true }).fill(input.action === "revise_after_payment" && !input.legal ? "4" : "1");
      if (input.action.startsWith("correct")) {
        await panel.getByLabel("用途", { exact: true }).fill(input.newPurpose);
        await line
          .getByLabel("使用人", { exact: true })
          .selectOption(input.assigneeIds || "emp");
      }
      if (input.action === "correct_remaining") {
        await expect(panel.locator("fieldset")).toHaveCount(1);
        await expect(line.getByLabel("商品", { exact: true })).toHaveValue(
          "sandbox-seat",
        );
        await expect(line.getByLabel("数量", { exact: true })).toHaveValue("2");
        await expect(line.getByLabel("使用人", { exact: true })).toHaveValues(
          input.assigneeIds,
        );
      }
      await panel
        .getByRole("button", { name: "获取可信报价", exact: true })
        .click();
      await expect(
        panel.getByRole("button", { name: "确认报价并提交", exact: true }),
      ).toBeEnabled();
      if (input.action === "revise_after_payment") {
        await paymentCheckpoint();
        await writeFile(input.quoteReady, "quoted");
        await waitForFile(input.paymentReady);
      } else if (input.action === "revise_expired") {
        await writeFile(input.quoteReady, "quoted");
        await waitForFile(input.expireQuote);
      }
      const pending = page.waitForResponse(
        (response) =>
          response.request().method() === "POST" &&
          new URL(response.url()).pathname.endsWith("/revise"),
      );
      await panel
        .getByRole("button", { name: "确认报价并提交", exact: true })
        .click();
      const response = await pending;
      if (input.action === "revise_after_payment") {
        expect(response.status()).toBe(409);
        await expect(panel.getByRole("alert")).toContainText("修订未提交");
        await expect(panel.getByRole("alert")).toContainText("已付");
        await expect(line.getByLabel("数量", { exact: true })).toHaveValue(input.legal ? "1" : "4");
        await expect(panel.getByRole("button", { name: "刷新", exact: true })).toBeEnabled();
        await expect(panel.getByRole("button", { name: "确认报价并提交" })).toBeDisabled();
        if (input.legal) {
          await panel.getByRole("button", {name: "获取可信报价"}).click();
          await expect(panel.getByRole("button", {name: "确认报价并提交"})).toBeEnabled();
          const amounts = panel.getByRole("region", {name: "修订金额核对"});
          for (const [label, value] of [["原单已付", "165.00"], ["剩余应付", "4,999.00"], ["整单审批口径", "5,164.00"]]) {
            await expect(amounts.getByText(label).locator("..")).toContainText(value);
          }
        } else {
          await expect(panel.getByRole("button", { name: "获取可信报价" })).toBeDisabled();
        }
        await page.screenshot({ path: path.join(input.output, "desktop.png"), fullPage: true });
        await page.setViewportSize({width: 390, height: 844});
        await page.screenshot({ path: path.join(input.output, "mobile.png"), fullPage: true });
      } else if (input.action === "revise_expired") {
        expect(response.status(), await response.text()).toBe(409);
        await expect(panel.getByRole("alert")).toContainText(
          "procurement_quote_changed_or_expired",
        );
        await page.reload();
        panel = await login(page, input.actor);
        const original = await openTask(
          page,
          panel,
          input.purpose,
          input.expectedParentStatus,
          input.requestId,
        );
        await expect(original).toContainText(input.expectedParentGate);
        report.parentAfterRejectedRevision = await original.innerText();
      } else {
        expect(response.status(), await response.text()).toBe(200);
        const body = await response.json();
        report.submission = {
          id: body.id,
          plan_hash: body.plan_hash,
          total_cents: body.snapshot.procurement.total_cents,
          gates: body.gates.map((gate) => ({
            gate_id: gate.gate_id,
            status: gate.status,
            decision: gate.decision,
          })),
          status: body.status,
        };
        await expect(
          panel.getByRole("heading", { name: `申请 ${body.id}`, exact: true }),
        ).toBeVisible();
      }
    } else {
      if (input.status)
        await expect(detail).toContainText(statusText(input.status));
      if (input.actor === "finance") {
        report.detail = await panel.locator("article").innerText();
        await page.evaluate(() => { location.hash = '/workspace/finance'; });
        await expect(panel).toContainText("已对账");
        report.account = await panel.innerText();
      }
    }
    if (!input.action.startsWith("revise_expired") && !report.detail)
      report.detail = await panel.locator("article").innerText();
  }
  expect(report.errors).toEqual([]);
  report.result = "passed";
} catch (error) {
  report.result = "failed";
  report.failure = String(error);
  throw error;
} finally {
  if (input.action === "revise_after_payment") await paymentCheckpoint();
  await page.screenshot({
    path: path.join(input.output, "page.png"),
    fullPage: true,
  });
  if (leadPage && !leadPage.isClosed()) await leadPage.close();
  await writeFile(
    path.join(input.output, "browser.json"),
    JSON.stringify(report, null, 2),
  );
  await browser.close();
}
