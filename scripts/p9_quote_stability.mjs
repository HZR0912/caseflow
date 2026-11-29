// Real browser and HTTP only: observe timing without replacing any business response.
import { createRequire } from "node:module";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "apps/web/package.json"));
const { chromium, expect } = require("@playwright/test");
const config = JSON.parse(process.env.CASEFLOW_QUOTE_PROBE);
await mkdir(config.output, { recursive: true });
const report = { status: "running", samples: [], errors: [] };
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});

async function sample(label) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const row = { label, quotes: [], reads: [], status: "running" };
  let quoteStarted;
  report.samples.push(row);
  page.on("pageerror", (error) => report.errors.push(String(error)));
  page.on("requestfinished", (request) => {
    const pathname = new URL(request.url()).pathname;
    if (
      !["/v1/procurement/quote", "/v1/procurement/available-licenses"].includes(
        pathname,
      )
    )
      return;
    const timing = request.timing();
    const read = {
      path: pathname,
      duration_ms: timing.responseEnd,
      item_id: request.postDataJSON()?.item_id,
    };
    row.reads.push(read);
    if (pathname === "/v1/procurement/quote") row.quotes.push(read);
  });
  try {
    await page.goto(config.baseUrl + "/approvals#procurement");
    await page.locator("#credential").fill("hr");
    await page.getByRole("button", { name: "进入工作台", exact: true }).click();
    const panel = page.locator(".procurement-panel");
    await expect(
      panel.locator("table").first().locator("tbody tr"),
    ).toHaveCount(5);
    await panel
      .getByLabel("用途", { exact: true })
      .fill("演示前两行报价稳定性复核");
    for (const [index, item] of ["ci-seat", "sandbox-seat"].entries()) {
      if (index)
        await panel
          .getByRole("button", { name: "增加商品", exact: true })
          .click();
      const line = panel.locator("fieldset").nth(index);
      await line.getByLabel("商品", { exact: true }).selectOption(item);
      await line.getByLabel("数量", { exact: true }).fill(String(index + 1));
    }
    quoteStarted = performance.now();
    await panel
      .getByRole("button", { name: "获取可信报价", exact: true })
      .click();
    // Keep the original five-second acceptance window; do not hide latency by extending it.
    await expect(
      panel.getByRole("button", { name: "确认报价并提交", exact: true }),
    ).toBeEnabled({ timeout: 5000 });
    row.ready_ms = performance.now() - quoteStarted;
    await expect.poll(() => row.quotes.length).toBe(2);
    row.status = "passed";
    if (label === "serial-0")
      await page.screenshot({
        path: path.join(config.output, "two-line-quote.png"),
        fullPage: true,
      });
  } catch (error) {
    row.status = "failed";
    row.error = String(error);
    if (quoteStarted !== undefined)
      row.elapsed_at_failure_ms = performance.now() - quoteStarted;
    await page.screenshot({
      path: path.join(config.output, `${label}-failed.png`),
      fullPage: true,
    });
  } finally {
    await context.close();
  }
}

try {
  for (let i = 0; i < 5; i++) await sample(`serial-${i}`);
  for (let batch = 0; batch < 3; batch++) {
    await Promise.all(
      Array.from({ length: 3 }, (_, i) => sample(`concurrent-${batch}-${i}`)),
    );
  }
  const durations = report.samples
    .map((s) => s.ready_ms)
    .filter(Number.isFinite)
    .sort((a, b) => a - b);
  report.summary = {
    samples: report.samples.length,
    passed: report.samples.filter((s) => s.status === "passed").length,
    maximum_concurrent_pages: 3,
    successful_p50_ready_ms: durations[Math.ceil(durations.length * 0.5) - 1],
    successful_p95_ready_ms: durations[Math.ceil(durations.length * 0.95) - 1],
    successful_max_ready_ms: durations.at(-1),
  };
  report.status =
    report.summary.passed === 14 && !report.errors.length ? "passed" : "failed";
} finally {
  await browser.close();
  await writeFile(
    path.join(config.output, "quote-stability.json"),
    JSON.stringify(report, null, 2),
  );
}
console.log(JSON.stringify(report.summary));
if (report.status !== "passed") process.exitCode = 1;
