import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import path from "node:path";

const require = createRequire(path.resolve("apps/web/package.json"));
const { chromium, expect: baseExpect } = require("@playwright/test");
const expect = baseExpect.configure({ timeout: 7000 });
const { base, cases, rehearsal } = JSON.parse(
  readFileSync(process.argv[2], "utf8"),
);
const browser = await chromium.launch({
  channel: process.platform === "win32" ? "msedge" : undefined,
  args: ["--disable-background-networking"],
});
const emit = (value) => console.log(JSON.stringify(value));
const send = (page, endpoint, click, record) => {
  const capture = page
    .waitForResponse(
      (r) =>
        new URL(r.url()).pathname.endsWith(endpoint) &&
        r.request().method() === "POST",
      { timeout: 48000 },
    )
    .then(async (r) => {
      const evidence = { status: r.status(), result: await r.json() };
      record(evidence);
      return evidence;
    });
  return Promise.all([capture, click()]).then(([response]) => response);
};

try {
  for (const fixture of cases) {
    const context = await browser.newContext({ serviceWorkers: "block" });
    await context.route("**/*", (r) =>
      new URL(r.request().url()).origin === base ? r.continue() : r.abort(),
    );
    const page = await context.newPage();
    const results = fixture.turns.map((t) => ({ id: t.id, result: "not_run" }));
    let active = results[0];
    let failedAt = "login";
    try {
      await page.goto(base + "/approvals");
      await page.locator("#credential").fill(fixture.actor);
      await page.locator(".login-submit").click();
      const toggle = page.getByRole("button", {
        name: "办事助手",
        exact: true,
      });
      await expect(toggle).toBeEnabled();
      if ((await toggle.getAttribute("aria-pressed")) !== "true")
        await toggle.click();
      for (const [i, turn] of fixture.turns.entries()) {
        active = results[i];
        await page.setExtraHTTPHeaders({ "X-C8-Sentence": turn.id });
        const input = page.getByLabel(i ? "描述需求" : "直接说要办的事", {
          exact: true,
        });
        const button = page.getByRole("button", {
          name: i ? "发送并查证" : "发送",
          exact: true,
        });
        failedAt = "frozen_input";
        await input.fill(turn.text);
        const run = page
          .waitForResponse(
            (r) =>
              new URL(r.url()).pathname.endsWith("/runs") &&
              r.request().method() === "POST",
            { timeout: 48000 },
          )
          .then(async (r) => {
            active.investigation = {
              status: r.status(),
              result: await r.json(),
            };
            return active.investigation;
          });
        // A non-business route intentionally has no run; avoid an unhandled timeout on teardown.
        run.catch(() => {});
        if (!i) {
          failedAt = "routing";
          const route = await send(
            page,
            "/routing",
            () => button.click(),
            (x) => {
              active.routing = x;
            },
          );
          const data = route.result;
          active.misrouted =
            data.kind !== "business" ||
            data.business !== fixture.business ||
            Boolean(data.second);
          const mode =
            rehearsal && fixture.route_mode === "model"
              ? "test_model"
              : fixture.route_mode;
          expect(route.status).toBe(200);
          expect(active.misrouted).toBe(false);
          expect(data.mode).toBe(mode);
          expect(data.reason).toBeNull();
          expect(data.can_start).toBe(true);
        } else {
          active.routing = { inherited_from: results[0].id };
          active.misrouted = false;
          await button.click();
        }
        failedAt = "investigation";
        const investigation = await run;
        expect(investigation.status).toBe(200);
        expect(investigation.result.mode).toBe(
          rehearsal ? "test_model" : "model",
        );
        const result = investigation.result.result;
        const explanation = result.explanation;
        const proof = page.getByLabel("查证结果");
        await expect(proof).toBeVisible();
        active.explanation_kind = explanation?.kind ?? null;
        active.page_explanation = await proof.innerText();
        const edit = page.getByLabel("采购方案编辑");
        const generate = edit.getByRole("button", {
          name: "按此建议生成办理单",
          exact: true,
        });
        failedAt = turn.end;
        if (turn.end === "ask") {
          expect(explanation?.ask?.type).toBe(turn.ask);
          if (turn.question) {
            expect(explanation.ask.question).toBe(turn.question);
            await expect(
              page.getByText(turn.question, { exact: true }).first(),
            ).toBeVisible();
          }
          if (turn.kind) expect(explanation.kind).toBe(turn.kind);
          if (turn.ask === "quantity") {
            expect(explanation.ask.options.map((o) => o.value)).toEqual([
              1, 2, 3, 4, 5,
            ]);
            await expect(
              page.getByText("要几席？", { exact: true }).first(),
            ).toBeVisible();
          }
          if (turn.ask === "date") {
            expect(explanation.ask.options).toHaveLength(3);
            await expect(page.getByTestId("explanation-ask")).toBeVisible();
          }
          if (turn.ask === "item") {
            expect(
              (result.observations ?? []).some(
                (o) => o.tool === "catalog" && !o.items.length,
              ),
            ).toBe(true);
            await expect(proof).toContainText("目录里没有找到");
          }
          await expect(
            page.getByRole("button", { name: "确认并提交", exact: true }),
          ).toHaveCount(0);
        } else {
          expect(result.reason).toBeNull();
          expect(result.decision?.procurement_draft?.quantity).toBe(
            turn.quantity,
          );
          expect(result.decision?.procurement_draft?.purpose).toBe(
            turn.purpose,
          );
          expect(result.decision?.procurement_draft?.item_ids).toEqual([
            "ci-seat",
          ]);
          if (turn.self_notice)
            await expect(edit).toContainText('使用人按"为我"认定为');
          if (turn.pick_self && !(await generate.count())) {
            await edit
              .locator('[data-ask-type="person"] button')
              .filter({ hasText: /\bemp\b/ })
              .click();
            active.local_assignee_choice = true;
          }
          await expect(generate).toBeEnabled();
          const response = await send(
            page,
            "/proposals",
            () => generate.click(),
            (x) => {
              active.proposal = x;
            },
          );
          expect(response.status).toBe(200);
          const sheet = page.getByLabel("方案区");
          await expect(sheet).toContainText("待你确认");
          await expect(sheet).toContainText(turn.purpose);
          active.page_sheet = await sheet.innerText();
        }
        active.result = "passed";
      }
    } catch (error) {
      active.result = "failed";
      active.failed_at = failedAt;
      active.diagnostic = String(error).slice(0, 1800);
    } finally {
      for (const result of results) emit(result);
      await context.close();
    }
  }
} finally {
  await browser.close();
}
