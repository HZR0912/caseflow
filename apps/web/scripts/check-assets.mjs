import { chromium, expect } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import path from "node:path";

// Browser rendering only; real authorization is covered separately by the
// PostgreSQL + OPA + API/provider integration suite.
const output = path.resolve("tmp/assets");
await mkdir(output, { recursive: true });
const browser = await chromium.launch({ headless: true, channel: process.platform === "win32" ? "msedge" : undefined });
let saved = false, revoked = false;
const system = { status: "complete", complete: true, pages: 1, observed_at: "2026-10-28T08:00:00Z", unknown_reasons: [], items: [] };
const snapshot = {
  id: "saved-inventory", status: "partial", updated_at: "2026-10-28T08:00:00Z",
  systems: {
    identity: { ...system, status: "unknown", complete: false, unknown_reasons: ["session_inventory_unknown"], items: [{ id: "account:protected-personnel-account", resource_type: "account", protected: true, protection_reasons: ["emergency_account"], unknown_reasons: ["session_inventory_unknown"], version: "v1", facts: { active: true } }] },
    code: system, ticket: system,
    money: { ...system, status: "unknown", complete: false, unknown_reasons: ["financial_details_restricted", "subscription_unknown"], items: [{ id: "license:assigned-license", resource_type: "license", protected: false, protection_reasons: [], unknown_reasons: ["financial_details_restricted"], version: "v1", facts: { subscription_status: "unknown", binding_is_refund: false } }] },
  },
};
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1050 } });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.route("**/v1/**", async route => {
    const pathname = new URL(route.request().url()).pathname;
    if (revoked) return route.fulfill({ status: 403, json: { detail: "subject_inactive" } });
    let json;
    if (pathname.endsWith("/identity")) json = { id: "emp", role: "employee", tenant: "test", can_create: true, can_review: false, can_execute: false, can_reconcile: false, can_resolve: false };
    else if (pathname === "/v1/assets/subjects") json = { items: [{ id: "emp", department_id: "front" }], complete: true };
    else if (pathname === "/v1/assets/inventories") {
      expect(route.request().postDataJSON()).toEqual({ person_id: "emp", page_size: 50 });
      saved = true; json = snapshot;
    } else if (pathname.endsWith("/latest")) json = saved ? snapshot : null;
    else json = { items: [] };
    await route.fulfill({ json });
  });
  const login = async () => {
    await page.getByLabel("工作访问码").fill("synthetic-ui-token");
    await page.getByRole("button", { name: "进入工作台", exact: true }).click();
    await page.getByRole("button", { name: "资产盘点", exact: true }).click();
  };
  await page.goto(process.env.CASEFLOW_BROWSER_URL || "http://127.0.0.1:5187/approval-assets/");
  await login();
  await page.getByRole("button", { name: "开始只读盘点", exact: true }).click();
  const panel = page.getByRole("region", { name: "受限资产盘点" });
  await expect(panel).toContainText("saved-inventory");
  await expect(panel).toContainText("受保护");
  await page.screenshot({ path: path.join(output, "inventory-desktop.png"), fullPage: true });
  await page.reload();
  await login();
  await expect(panel).toContainText("saved-inventory");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(output, "inventory-mobile.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  revoked = true;
  await expect(page.getByRole("button", { name: "进入工作台", exact: true })).toBeVisible({ timeout: 10000 });
  await expect(page.getByText("account:protected-personnel-account")).toHaveCount(0);
  expect(errors).toEqual([]);
  console.log("P3-A browser passed: scoped target, inventory, saved refresh, protection/unknown, mobile, revocation clearing. Simulated API only.");
} finally { await browser.close(); }
