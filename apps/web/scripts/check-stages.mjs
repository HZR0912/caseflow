import { chromium, expect } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import path from "node:path";

// Browser rendering/interaction only. Authorization and effects are verified by
// test_stage_workflow_integration.py against real PostgreSQL/OPA/MockCorp.
const url = process.env.CASEFLOW_BROWSER_URL || "http://127.0.0.1:5187/approval-assets/";
const output = path.resolve("tmp/stages");
await mkdir(output, { recursive: true });
const browser = await chromium.launch({ headless: true, channel: process.platform === "win32" ? "msedge" : undefined });
const errors = [];
const row = {
  id: "stage-browser", workflow_version: 2, auto_execute: true,
  requester: "employee", status: "awaiting_approval", plan_hash: "a".repeat(64),
  expires_at: "2099-01-01T00:00:00Z", expired: false, current_gate: "access",
  waiting_reason: "awaiting_qualified_approver", candidate_ids: ["security"],
  gates: [
    { gate_id: "foundation", ordinal: 1, status: "completed", contract: { required_capabilities: ["team_lead.approve"], expires_at: "2099-01-01T00:00:00Z" }, decision: { actor: "lead", decision: "approve", reason: "确认基础账号" } },
    { gate_id: "access", ordinal: 2, status: "pending", contract: { required_capabilities: ["security_admin.approve"], expires_at: "2099-01-01T00:00:00Z" } },
  ],
  snapshot: { facts: { role: "工程师", employees: [{ name: "[PERSON_1]", username: "[ACCOUNT_1]" }] }, plan: { steps: [] }, preview: { steps: [] } },
  execution: { status: "stage_completed", steps: [{ step_id: "p1_user", operation: "identity.create_user", status: "succeeded", attempts: 1 }] },
};
let lastDecision;
let executeCalls = 0;
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1050 } });
  page.on("pageerror", e => errors.push(e.message));
  await page.route("**/v1/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    const actor = request.headers().authorization?.includes("security-token") ? "security" : "employee";
    let body;
    if (pathname.endsWith("/identity")) body = { id: actor, role: actor === "security" ? "security_admin" : "employee", tenant: "test", can_create: true, can_review: actor === "security", can_execute: false, can_reconcile: false, can_resolve: false };
    else if (pathname.endsWith("/events")) body = { items: [
      { id: 1, gate_id: "foundation", step_id: "p1_user", actor: "svc:workflow", status: "succeeded", created_at: "2026-10-28T00:00:00Z", summary: {} },
      ...(row.status === "succeeded" ? [{ id: 2, gate_id: "access", actor: "svc:workflow", status: "succeeded", created_at: "2026-10-28T00:05:00Z", summary: {} }] : []),
    ], next_cursor: row.status === "succeeded" ? 2 : 1, has_more: false };
    else if (pathname.endsWith("/background")) body = { job: null };
    else if (pathname.endsWith("/preferences")) body = { items: [] };
    else if (pathname.endsWith("/decision")) {
      lastDecision = request.postDataJSON();
      expect(actor).toBe("security");
      expect(lastDecision.gate_id).toBe("access");
      row.status = "succeeded";
      row.current_gate = null;
      row.waiting_reason = "succeeded";
      row.candidate_ids = [];
      row.gates[1].status = "completed";
      row.execution.status = "succeeded";
      body = row;
    } else if (pathname.endsWith("/execute")) {
      executeCalls++;
      throw new Error("P2 browser must not call execute");
    } else if (pathname === "/v1/approval-requests") body = { items: [{ ...row, can_decide: actor === "security" && row.status === "awaiting_approval" }] };
    else if (pathname.endsWith(row.id)) body = { ...row, can_decide: actor === "security" && row.status === "awaiting_approval" };
    else body = { items: [] };
    await route.fulfill({ json: body });
  });
  const login = async token => {
    await page.getByLabel("工作访问码").fill(token);
    await page.getByRole("button", { name: "进入工作台", exact: true }).click();
  };
  await page.goto(url + "#request/" + row.id);
  await login("employee-token");
  await expect(page.locator(".stage-gates")).toContainText("独立安全审批人");
  await expect(page.getByRole("button", { name: "批准计划", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "开始办理", exact: true })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "业务时间线" })).toContainText("创建员工账号");
  await page.screenshot({ path: path.join(output, "access-waiting-desktop.png"), fullPage: true });
  await page.reload();
  await login("security-token");
  await expect(page.getByRole("button", { name: "批准计划", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "批准计划", exact: true }).click();
  await expect(page.locator(".next-action")).toContainText("已完成");
  expect(lastDecision.operation_id).toBeTruthy();
  expect(executeCalls).toBe(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(output, "completed-mobile.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(errors).toEqual([]);
  console.log("P2 browser passed: durable stage cards/timeline rendering, refresh, independent access decision, no execute, completed/mobile; simulated API only.");
  console.log("Screenshots: " + output);
} finally {
  await browser.close();
}
