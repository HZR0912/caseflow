import { chromium, expect } from "@playwright/test";
import { spawn } from "node:child_process";
import { mkdir } from "node:fs/promises";
import path from "node:path";

// Actual browser rendering and forms; API responses are synthetic. The separate
// PostgreSQL/OPA/MCP suite proves authorization and supplier effects.
const output = path.resolve("tmp/asset-operations");
await mkdir(output, { recursive: true });
const url = process.env.CASEFLOW_BROWSER_URL || "http://127.0.0.1:5189/approval-assets/";
const vite = process.env.CASEFLOW_BROWSER_URL ? null : spawn(
  process.execPath, ["node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", "5189", "--strictPort"],
  { stdio: "ignore", windowsHide: true },
);
let browser;
try {
  for (let attempt = 0; ; attempt++) {
    try { if ((await fetch(url)).ok) break; } catch {}
    if (attempt >= 100 || (vite && vite.exitCode !== null)) throw new Error("Vite did not start");
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  browser = await chromium.launch({ headless: true, channel: process.platform === "win32" ? "msedge" : undefined });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1050 } });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  let submitted = false, revoked = false, stage = "foundation";
  const item = (id, resource_type, facts = {}) => ({ id, resource_type, facts, version: "a".repeat(64), protected: false, protection_reasons: [], unknown_reasons: [] });
  const system = { status: "complete", complete: true, pages: 1, unknown_reasons: [], items: [] };
  const snapshot = {
    id: "00000000-0000-0000-0000-000000000001", person_id: "target", complete: true, status: "complete", updated_at: "2026-10-28T08:00:00Z",
    systems: { identity: system, ticket: system, money: system, code: { ...system, items: [
      item("repository:repo", "repository"), item("membership:member", "membership"),
      item("account:source", "account", { external_id: "source" }),
    ] } },
  };
  await page.route("**/v1/**", async route => {
    const pathname = new URL(route.request().url()).pathname;
    if (revoked) return route.fulfill({ status: 403, json: { detail: "subject_inactive" } });
    let json = { items: [] };
    if (pathname.endsWith("/identity")) json = { id: "operator", role: "finance", tenant: "test", can_create: true, can_review: true, can_execute: false, can_reconcile: false, can_resolve: false };
    else if (pathname === "/v1/assets/subjects") json = { items: [{ id: "target", department_id: "front" }], complete: true };
    else if (pathname.endsWith("/latest")) json = snapshot;
    else if (pathname === "/v1/assets/operations/preview") {
      const payload = route.request().postDataJSON();
      expect(payload.actions.map(a => a.operation)).toEqual(["code.transfer_owner", "code.revoke_member"]);
      expect(payload.actions[0].arguments.receiver_account_id).toBe("receiver");
      expect(payload.actions.every(a => a.arguments.expected_version === "a".repeat(64))).toBe(true);
      json = { confirmation_digest: "confirmed-plan", auto_confirmation: "server-signed-confirmation" };
    } else if (pathname === "/v1/assets/operations") {
      const payload = route.request().postDataJSON();
      expect(payload.auto_execute).toBe(true);
      expect(payload.auto_confirmation).toBe("server-signed-confirmation");
      expect(payload.confirmed_plan_digest).toBe("confirmed-plan");
      expect(route.request().headers()["idempotency-key"]).toBeTruthy();
      submitted = true; json = { id: "asset-request" };
    } else if (pathname === "/v1/approval-requests/asset-request") {
      json = { id: "asset-request", status: stage === "done" ? "succeeded" : "awaiting_approval", current_gate: stage === "done" ? null : stage, candidate_ids: stage === "foundation" ? ["lead"] : ["security"] };
    } else if (pathname.endsWith("/asset-request/effects")) {
      json = { items: stage === "foundation" ? [] : [{ receipt_key: "cf7:original", operation: "code.transfer_owner", resource_id: "repository:repo", after_version: "after-resource-version", changes: [{ before: ["source"], after: ["receiver"] }] }] };
    }
    await route.fulfill({ json });
  });
  const login = async () => {
    await page.getByLabel("工作访问码").fill("synthetic-ui-token");
    await page.getByRole("button", { name: "进入工作台", exact: true }).click();
    await page.getByRole("button", { name: "资产盘点", exact: true }).click();
  };
  await page.goto(url);
  await login();
  const panel = page.getByRole("region", { name: "阶段资产操作" });
  await panel.locator("select").nth(0).selectOption("repository:repo");
  await panel.locator("select").nth(1).selectOption("membership:member");
  await panel.locator("select").nth(2).selectOption("source");
  await panel.locator("input").fill("receiver");
  await panel.getByRole("button", { name: "核对限定计划" }).click();
  await expect(panel).toContainText("尚未批准");
  await panel.getByRole("button", { name: "确认并提交双关口自动办理" }).click();
  await expect(panel).toContainText("foundation");
  expect(submitted).toBe(true);
  stage = "access";
  await expect(panel).toContainText("cf7:original", { timeout: 10000 });
  await expect(panel).toContainText("security");
  await panel.getByText("已提交的前后变化").click();
  await expect(panel).toContainText("receiver");
  await page.screenshot({ path: path.join(output, "access-receipt.png"), fullPage: true });
  await page.reload();
  await login();
  await expect(panel).toContainText("after-resource-version");
  stage = "done";
  await expect(panel).toContainText("succeeded", { timeout: 10000 });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(output, "completed-mobile.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  revoked = true;
  await expect(page.getByRole("button", { name: "进入工作台", exact: true })).toBeVisible({ timeout: 10000 });
  await expect(page.getByText("cf7:original")).toHaveCount(0);
  expect(errors).toEqual([]);
  console.log("P3-B browser passed: bounded form/confirmation, both gates, effects/versions/receipt, refresh, mobile, revocation clearing. Synthetic API only.");
} finally {
  if (browser) await browser.close();
  if (vite) vite.kill();
}
