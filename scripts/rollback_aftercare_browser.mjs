// Observe genuine UI, HTTP responses and compiled assets. Never synthesize API data.
import { createRequire } from "node:module";
import { createHash } from "node:crypto";
import { access, writeFile } from "node:fs/promises";
import path from "node:path";
const require = createRequire(
  new URL("../apps/web/package.json", import.meta.url),
);
const { chromium, expect } = require("@playwright/test");
const cfg = JSON.parse(process.env.CASEFLOW_R1_BROWSER);
const hash = (value) => createHash("sha256").update(value).digest("hex");
const trace = { phase: cfg.phase, calls: [], steps: [], passed: false };
const browser = await chromium.launch({
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
page.setDefaultTimeout(7000);
const safePath = (raw) =>
  new URL(raw).pathname.replace(
    /[a-f\d]{8}-[a-f\d-]{27,}/gi,
    (id) => "id-" + hash(id).slice(0, 10),
  );
const pathOf = (r) => new URL(r.url()).pathname;
const calls = [];
const observe = (p) => p.on("response", (r) => {
  if (
    !pathOf(r).startsWith("/v1/") &&
    !pathOf(r).startsWith("/approval-assets/")
  )
    return;
  const req = r.request(),
    key = req.headers()["idempotency-key"];
  calls.push(r);
  trace.calls.push({
    ms: Math.round(performance.now()),
    method: req.method(),
    path: safePath(r.url()),
    status: r.status(),
    key: key ? hash(key).slice(0, 12) : undefined,
  });
});
observe(page);
const capacityColumn = (p) => p.getByRole("region", { name: "经授权可办剩余额度" });
const shot = (name, p = page) =>
  p.screenshot({
    path: path.join(cfg.shots, name + ".png"),
    mask: [p.locator("#credential,input[type=password]")],
    animations: "disabled",
  });
async function followupBoundary(p, prefix, root) {
  const endpoint = `${prefix}/followup/approval/${root}`;
  const follow = p.getByRole("region", { name: "提交后跟进" });
  const response = calls.filter((r) => pathOf(r) === endpoint && r.ok()).at(-1)
    ?? await p.waitForResponse((r) => pathOf(r) === endpoint && r.ok());
  const view = await response.json();
  await expect(follow.locator(".followup-status")).toBeVisible();
  const labels = { open_request: "进入原办理流程核对", reconcile: "进入原键核对", review_remaining: "核对保留效果与原补正流程" };
  for (const [id, label] of Object.entries(labels)) {
    const allowed = (id === "open_request" || view.facts.progress.state !== "manually_closed")
      && view.facts.allowed_actions.some((item) => item.id === id)
      && view.actions.some((item) => item.id === id && typeof item.token === "string" && item.token);
    await expect(follow.getByRole("button", { name: label, exact: true })).toHaveCount(allowed ? 1 : 0);
  }
  await expect(follow.getByRole("button", { name: /^(取消|退款|修订|修改|撤回)/ })).toHaveCount(0);
  trace.steps.push({ name: "followup permission intersection", status: response.status() });
}
let stage = "launch", activePage = page;
try {
  trace.browser = browser.version();
  if (cfg.action === "detail") {
    stage = "detail " + cfg.kind;
    await page.goto(cfg.origin + "/approvals" + cfg.detailHash);
    await page.locator("#credential").fill(cfg.actor);
    await page.getByRole("button", { name: "进入工作台" }).click();
    if (cfg.kind === "approve") {
      const reason = page.getByLabel("审批理由", { exact: true });
      if (await reason.isVisible())
        await reason.fill("验收核对独立审批范围及席位");
      const decision = page.getByRole("button", {
        name: /^(安全授权批准|批准当前关口|独立财务付款批准|主管批准|.*退款批准|.*采购批准)$/,
      });
      const [r] = await Promise.all([
        page.waitForResponse((r) => pathOf(r).endsWith("/decision")),
        decision.click(),
      ]);
      expect(r.status()).toBe(200);
    } else if (cfg.kind === "resolve") {
      await page.getByRole("button", { name: /在线核定/ }).click();
      const f = page.getByRole("form", { name: "独立财务裁决" });
      await f.getByRole("spinbutton").fill(String(cfg.amount));
      await f.locator("textarea").fill("验收按单席扣除手续费");
      const [r] = await Promise.all([
        page.waitForResponse((r) => pathOf(r).endsWith("/resolve")),
        f.locator("button[type=submit]").click(),
      ]);
      expect(r.status()).toBe(200);
      await expect(
        page.getByRole("region", { name: "退席退款进度与核定" }),
      ).not.toContainText("已回账");
    } else if (cfg.kind === "projection") {
      if (cfg.free !== undefined) await expect(capacityColumn(page)).toContainText(`${cfg.free} 席`);
      if (cfg.seat && cfg.historical) {
        const hist = page.getByRole("region", { name: "历史交付记录" }).getByRole("listitem");
        const current = page.getByRole("region", { name: "当前实际持有人" }).getByRole("listitem");
        await expect(hist).toHaveCount(1);
        await expect(hist).toContainText(cfg.seat);
        await expect(hist).toContainText(`交付时接收人：${cfg.historical}`);
        await expect(current).toHaveCount(1);
        await expect(current).toContainText(cfg.seat);
        await expect(current).toContainText(cfg.holder);
      }
      if (cfg.refunded !== undefined) {
        const refund = page.getByRole("region", { name: "退席退款进度与核定" });
        await expect(refund).toBeVisible();
        if (cfg.refunded) await expect(refund).toContainText("已回账");
        else await expect(refund).not.toContainText("已回账");
      }
    } else if (cfg.kind === "restore-blocked") {
      const rejected = page.getByRole("row").filter({ hasText: "http_409" });
      await expect(rejected).toHaveCount(1);
      await expect(rejected).toBeVisible();
      await expect(page.getByRole("button", { name: /^(恢复席位|恢复差异|撤销停用)$/ })).toHaveCount(0);
      trace.steps.push({ name: stage, workerCode: "http_409" });
    } else if (cfg.kind === "cannot-resolve") {
      await expect(page.getByRole("region", { name: "退席退款进度与核定" })).toBeVisible();
      await expect(page.getByRole("button", { name: /在线核定/ })).toHaveCount(0);
    } else if (cfg.kind === "observe") {
      await expect(
        page.getByRole("region", { name: "退席退款进度与核定" }),
      ).toContainText("已回账");
    } else {
      throw new Error(`Unknown detail check: ${cfg.kind}`);
    }
    await shot(cfg.kind);
  } else {
    const shell = await page.goto(
      cfg.origin + "/approvals#/assistant" + (cfg.sid ? "/" + cfg.sid : ""),
    );
    expect(shell.status()).toBe(200);
    expect(hash(await shell.body())).toBe(cfg.index);
    expect(
      calls.some((r) => pathOf(r).startsWith("/approval-assets/") && r.ok()),
    ).toBeTruthy();
    stage = "login";
    const actor = ["lead-entry", "restore-history", "restore-stock"].includes(cfg.phase) ? "lead" : "emp";
    await page.locator("#credential").fill(actor);
    await page.getByRole("button", { name: "进入工作台", exact: true }).click();
    const box = cfg.phase === "refunded-seat-rebind" ? page.locator("#assistant-input") : page.locator("textarea:visible");
    await expect(box).toHaveCount(1);
    await shot("entry");
    if (cfg.phase === "rebind" || cfg.phase === "stop-refund") {
      const rebind = cfg.phase === "rebind";
      const path = rebind ? "/seat-rebind" : "/seat-refunds";
      const waitPost = (p, suffix) =>
        p.waitForResponse(
          (r) => r.request().method() === "POST" && pathOf(r).endsWith(suffix),
        );
      stage = rebind
        ? "employee rebind discovery"
        : "employee active seat refund";
      await box.fill(
        rebind ? "席位绑错了，改绑，不退款" : "我要给这个席位退款",
      );
      const [stock] = await Promise.all([
        page.waitForResponse((r) => pathOf(r).endsWith("/seat-aftercare")),
        page.getByRole("button", { name: "发送并查证" }).click(),
      ]);
      expect(stock.status()).toBe(200);
      const form = page.getByRole("region", {
        name: rebind ? "采购席位改绑" : "按席申请退款",
      });
      await expect(form).toBeVisible();
      if (rebind) {
        expect(await stock.text()).not.toMatch(
          /"(?:paid_cents|receipt_key)"\s*:/,
        );
        await expect(form).not.toContainText(/paid_cents|receipt_key/);
        const options = await stock.json();
        const order = options.orders.find((row) => row.order_id === cfg.order);
        const sourceSeat = order?.seats.find((s) => s.seat_id === cfg.seat);
        expect(sourceSeat).toBeTruthy();
        expect(sourceSeat.holder_person_id).toBeNull();
        const select = (label) => form.locator("label").filter({ hasText: label }).locator("select");
        await select(/^原购订单/).selectOption(cfg.order);
        const seatSelect = select(/^席位/);
        await seatSelect.selectOption(cfg.seat);
        await expect(seatSelect).toHaveValue(cfg.seat);
        const locked = form.getByLabel("锁定席位信息");
        await expect(locked).toContainText(cfg.seat);
        await expect(locked).toContainText("不可见或未核实");
        await expect(locked.locator("input,select,textarea")).toHaveCount(0);
        await select(/^新接收人/).selectOption("emp");
      } else {
        await expect(form).toContainText(/参考上限/);
        await form.getByRole("checkbox").first().check();
      }
      await form.locator("textarea").fill("验收核对已付席位");
      const [preview] = await Promise.all([
        waitPost(page, path + "/preview"),
        form
          .getByRole("button", { name: rebind ? "预览改绑" : "核对退席方案" })
          .click(),
      ]);
      expect(preview.status()).toBe(200);
      if (!rebind) expect((await preview.json()).route).toBe("b2");
      await shot("employee-preview");
      const [registered] = await Promise.all([
        waitPost(page, path),
        form
          .getByRole("button", {
            name: rebind ? "确认提交资产受理" : "确认提交退席申请",
          })
          .click(),
      ]);
      expect(registered.ok()).toBeTruthy();
      const intakeResult = await registered.json();
      expect(JSON.stringify(intakeResult)).toContain(
        rebind ? "pending_asset_review" : "pending_stop",
      );
      trace.steps.push({
        name: stage,
        branch: rebind ? "pending_asset_review" : "pending_stop",
      });
      await shot("employee-submitted");
      stage = "asset handler inventory";
      const handler = await browser.newPage({ viewport: { width: 1440, height: 960 } });
      observe(handler);
      activePage = handler;
      handler.setDefaultTimeout(7000);
      const detailHref = await page
        .getByRole("link", { name: "查看原申请", exact: true })
        .getAttribute("href");
      trace.detailHash = new URL(detailHref, page.url()).hash.replace(
        cfg.root,
        "{id}",
      );
      expect(trace.detailHash).toContain("{id}");
      await handler.goto(new URL(detailHref, page.url()).href);
      await handler.locator("#credential").fill("finance");
      await handler.getByRole("button", { name: "进入工作台" }).click();
      if (rebind) {
        const progress = handler.getByRole("region", { name: "席位改绑进度" });
        await progress.getByRole("button", { name: `查看受理单 ${intakeResult.case_id}`, exact: true }).click();
      }
      const inspect = handler.getByRole("button", {
        name: rebind ? /补盘点并预览/ : /核对停用席位/,
      });
      if (rebind) {
        const [review] = await Promise.all([
          handler.waitForResponse((r) => pathOf(r).endsWith(`/seat-rebinds/${intakeResult.case_id}`)
            && r.request().method() === "POST" && r.request().postDataJSON()?.preview === true),
          inspect.click(),
        ]);
        expect(review.status()).toBe(200);
        const inventory = await review.json();
        expect(inventory.selection).toMatchObject({ seat_id: cfg.seat, holder_person_id: "peer", receiver_person_id: "emp" });
      } else {
        await inspect.click();
      }
      const confirm = handler.getByRole("button", {
        name: rebind ? /确认提交改绑审批/ : /确认提交独立停用审批/,
      });
      const [child] = await Promise.all([
        handler.waitForResponse(
          (r) =>
            r.request().method() === "POST" && (rebind
              ? pathOf(r).endsWith(`/seat-rebinds/${intakeResult.case_id}`) && !!r.request().postDataJSON()?.confirmation
              : /\/stops\//.test(pathOf(r))),
        ),
        confirm.click(),
      ]);
      expect(child.ok()).toBeTruthy();
      trace.steps.push({ name: stage, status: child.status() });
      await handler.screenshot({
        path: cfg.shots + "/handler-child.png",
        mask: [handler.locator("#credential,input[type=password]")],
      });
    } else if (cfg.phase === "refunded-seat-rebind") {
      stage = "refunded seat cannot be selected for rebind";
      await box.fill("席位绑错了，改绑，不退款");
      const [stock] = await Promise.all([
        page.waitForResponse((r) => pathOf(r).endsWith("/seat-aftercare") && r.ok()),
        page.getByRole("button", { name: "发送并查证" }).click(),
      ]);
      const view = await stock.json();
      expect(view.orders.flatMap((row) => row.seats).some((seat) => seat.seat_id === cfg.seat)).toBe(false);
      const form = page.getByRole("region", { name: "采购席位改绑" });
      await expect(form).toBeVisible();
      await expect(form.locator("select option").filter({ hasText: cfg.seat })).toHaveCount(0);
      await expect(form.getByRole("button", { name: /预览改绑|确认提交资产受理/ })).toHaveCount(0);
      const refused = await page.request.post(cfg.origin + `/v1/assistant/conversations/${cfg.sid}/seat-rebind/preview`, {
        headers: { authorization: stock.request().headers().authorization },
        data: { request_id: cfg.root, order_id: cfg.order, seat_id: cfg.seat, reason: "已退席位不得改绑", receiver_person_id: "peer" },
      });
      expect(refused.status()).toBe(409);
      const error = await refused.json();
      expect(error.detail).toBe("seat_aftercare_evidence_unproven");
      trace.steps.push({ name: stage, status: refused.status(), code: error.detail });
      await shot("refunded-seat-not-selectable");
    } else if (cfg.phase === "refund-legacy") {
      stage = "legacy amount-only refund remains frozen";
      await box.fill("我要给这个席位退款，退1席未分配席位");
      const [stock] = await Promise.all([
        page.waitForResponse((r) => pathOf(r).endsWith("/seat-aftercare") && r.ok()),
        page.getByRole("button", { name: "发送并查证" }).click(),
      ]);
      const order = (await stock.json()).orders.find((row) => row.order_id === cfg.order);
      expect(order).toMatchObject({ blocked_reason: "seat_refund_legacy_frozen", refunded_count: 0, unassigned_count: 0 });
      const form = page.getByRole("region", { name: "按席申请退款" });
      await expect(form.getByText("该订单当前不能按席办理。")).toBeVisible();
      await expect(form.getByRole("spinbutton")).toBeDisabled();
      await expect(form.getByRole("button", { name: "确认提交退席申请" })).toHaveCount(0);
      const refused = await page.request.post(cfg.origin + `/v1/assistant/conversations/${cfg.sid}/seat-refunds/preview`, {
        headers: { authorization: stock.request().headers().authorization },
        data: { request_id: cfg.root, order_id: cfg.order, reason: "旧金额退款不得补记席数", seat_ids: [], unassigned_count: 1 },
      });
      expect(refused.status()).toBe(409);
      const error = await refused.json();
      expect(error.detail).toBe("seat_refund_legacy_frozen");
      trace.steps.push({ name: stage, status: refused.status(), code: error.detail, unassigned: order.unassigned_count });
      await shot("legacy-refund-frozen");
      stage = "open original legacy order and P5 request detail";
      for (const [label, rid] of [["legacy-original", cfg.root], ["p5-original", cfg.p5]]) {
        const [detail] = await Promise.all([
          page.waitForResponse((r) => pathOf(r) === `/v1/approval-requests/${rid}` && r.ok()),
          page.evaluate((id) => { location.hash = "/workspace/requests/" + id; }, rid),
        ]);
        const dto = await detail.json();
        expect(dto.id).toBe(rid);
        expect(Boolean(dto.snapshot?.onboarding_p5)).toBe(label === "p5-original");
        await expect(page.getByRole("button", { name: /按席申请退款|确认提交退席申请|预览改绑/ })).toHaveCount(0);
        trace.steps.push({ name: label, status: detail.status(), p5: Boolean(dto.snapshot?.onboarding_p5) });
        await shot(label);
      }
    } else if (cfg.phase === "refund-unknown") {
      stage = "unknown allocation blocks seat refund";
      await box.fill("我要给这个席位退款，退1席未分配席位");
      const [stock] = await Promise.all([
        page.waitForResponse((r) => pathOf(r).endsWith("/seat-aftercare") && r.ok()),
        page.getByRole("button", { name: "发送并查证" }).click(),
      ]);
      const options = await stock.json();
      const check = `/v1/procurement/requests/${cfg.root}/allocation-check`;
      expect(options.outcome_unknown).toBe(true);
      expect(options.allocation_check_url).toBe(check);
      const form = page.getByRole("region", { name: "按席申请退款" });
      await expect(form.getByRole("link", { name: "到原申请核对分配结果" })).toHaveAttribute("href", new RegExp(`${cfg.root}$`));
      await expect(form.getByRole("button", { name: "核对退席方案" })).toHaveCount(0);
      await expect(form.getByRole("button", { name: "确认提交退席申请" })).toHaveCount(0);
      const headers = { authorization: stock.request().headers().authorization };
      const refused = await page.request.post(cfg.origin + `/v1/assistant/conversations/${cfg.sid}/seat-refunds/preview`, {
        headers, data: { request_id: cfg.root, order_id: cfg.order, reason: "核对结果未知时禁止退席", seat_ids: [], unassigned_count: 1 },
      });
      expect(refused.status()).toBe(409);
      const error = await refused.json();
      expect(error.allocation_check_url).toBe(check);
      const cases = await page.request.get(cfg.origin + `/v1/procurement/requests/${cfg.root}/seat-refunds`, { headers });
      expect(cases.status()).toBe(200);
      expect(await cases.json()).toEqual({ cases: [], reviews: [] });
      trace.steps.push({ name: stage, status: refused.status(), code: error.detail, cases: 0 });
      await shot("unknown-refund-blocked");
    } else if (cfg.phase === "b1-intake") {
      stage = "ask for a refund of one unassigned seat";
      await box.fill("我要给这个席位退款，退1席未分配席位");
      await page
        .getByRole("button", { name: "发送并查证", exact: true })
        .click();
      const form = page.getByRole("region", { name: "按席申请退款" });
      await expect(form).toBeVisible();
      await expect(form).toContainText(/参考上限/);
      const quantity = form.getByRole("spinbutton");
      await quantity.fill("1");
      const reason = form.locator("textarea");
      await reason.fill("验收退回一席未分配许可");
      const wait = (suffix) =>
        page.waitForResponse(
          (r) => pathOf(r).endsWith(suffix) && r.request().method() === "POST",
        );
      const [preview] = await Promise.all([
        wait("/seat-refunds/preview"),
        form.getByRole("button", { name: "核对退席方案" }).click(),
      ]);
      expect(preview.status()).toBe(200);
      const pre = await preview.json();
      expect(pre.route).toBe("b1");
      expect(pre.confirmed_digest).toBeTruthy();
      await shot("refund-preview");
      const [submitted] = await Promise.all([
        wait("/seat-refunds"),
        form.getByRole("button", { name: "确认提交退席申请" }).click(),
      ]);
      expect(submitted.ok()).toBeTruthy();
      const request = submitted.request();
      const key = request.headers()["idempotency-key"];
      expect(key).toMatch(/^[a-f0-9-]{36}$/i);
      const replay = await page.request.post(request.url(), {
        data: request.postDataBuffer(),
        headers: await request.allHeaders(),
      });
      expect(replay.ok()).toBeTruthy();
      trace.steps.push({
        name: "B1 submitted and replayed",
        status: submitted.status(),
        replay: replay.status(),
        keyDigest: hash(key).slice(0, 12),
      });
    } else {
      stage = "lead first turn";
      const first = "先买后分配，采购2席 CI 并发席位";
      const second =
        "请现在先买 2 席 ci-seat 用于研发构建，人员下周再定，本次预算最多 200 元。";
      const send = page.getByRole("button", { name: /发送/ });
      const intake = () =>
        page.waitForResponse(
          (r) =>
            pathOf(r) === "/v1/assistant/procurement-intake" &&
            r.request().method() === "POST",
        );
      if (["lead-entry", "session-race"].includes(cfg.phase)) {
        const unmatched = async () => {
          await box.fill(first + "，用途：研发构建");
          const [response] = await Promise.all([intake(), send.click()]);
          const dto = await response.json();
          expect(response.status()).toBe(200);
          expect(dto.status).toBe("clarify");
          expect(dto.ask?.type).toBe("item");
          trace.steps.push({ name: "unmatched product", status: dto.status, ask: dto.ask.type });
          await shot("unmatched-product");
          // Reload to exercise an independent first turn, not continuation of the item question.
          await page.reload();
          await page.locator("#credential").fill(actor);
          await page.getByRole("button", { name: "进入工作台", exact: true }).click();
        };
        await unmatched();
      }
      if (cfg.phase === "lead-entry") {
        await box.fill("先买后分配，采购 2 席 ci-seat");
        const [firstHttp] = await Promise.all([intake(), send.click()]);
        const answer = await firstHttp.json();
        trace.steps.push({
          name: "first-intake",
          intent: answer.intent,
          status: answer.status,
          ask: answer.ask,
          purpose: answer.requirement?.purpose,
        });
        expect(firstHttp.status()).toBe(200);
        expect(answer.status).toBe("clarify");
        expect(answer.ask?.type).toBe("purpose");
        expect(answer.intent).toBe("start");
        await shot("missing-purpose");
      }
      await box.fill(second);
      let release;
      const gate = new Promise((resolve) => {
        release = resolve;
      });
      let held = false;
      await page.route(
        "**/v1/workspace/capabilities",
        async (route) => {
          const real = await route.fetch();
          held = true;
          await gate;
          await route.fulfill({ response: real });
        },
        { times: 1 },
      );
      const [completeHttp] = await Promise.all([intake(), send.click()]);
      const complete = await completeHttp.json();
      trace.steps.push({
        name: "complete-intake",
        intent: complete.intent,
        status: complete.status,
        ask: complete.ask,
      });
      expect(completeHttp.status()).toBe(200);
      await expect(page).toHaveURL(/#\/assistant\/[^/]+$/);
      const sid = new URL(page.url()).hash.split("/").at(-1);
      await expect.poll(() => held).toBe(true);
      release();
      const prefix = "/v1/assistant/conversations/" + sid;
      await expect
        .poll(() => calls.filter((r) => pathOf(r) === prefix && r.ok()).length)
        .toBeGreaterThan(0);
      trace.steps.push({ name: stage, sid: hash(sid).slice(0, 10) });
      const conversation = calls
        .filter((r) => pathOf(r) === prefix && r.request().method() === "GET")
        .at(-1);
      expect(conversation?.status()).toBe(200);
      const body = await conversation.json();
      trace.steps.push({
        name: "first response",
        keys: Object.keys(body),
        draftStatus: body.status,
      });
      await expect(page.locator("body")).toContainText("研发构建");
      expect(body.id ?? body.session_id).toBe(sid);
      if (cfg.phase === "lead-entry") {
        stage = "lead version conflict and local withdrawal";
        expect(complete.status).toBe("ready");
        const workspace = prefix + "/procurement-workspace";
        const headers = { authorization: conversation.request().headers().authorization };
        const state = async () => {
          const r = await page.request.get(cfg.origin + workspace, { headers });
          expect(r.status()).toBe(200);
          return r.json();
        };
        const baseline = await state();
        const conflict = await page.request.put(cfg.origin + workspace, {
          headers, data: { expected_version: baseline.version - 1,
            draft: { ...baseline.draft, purpose: "过时编辑不应保存" } },
        });
        expect(conflict.status()).toBe(409);
        const code = (await conflict.json()).detail;
        expect(code).toBe("assistant_version_conflict_reload_required");
        expect(await state()).toEqual(baseline);
        await page.getByRole("button", { name: "去采购工作台" }).click();
        const panel = page.locator(".procurement-panel");
        await panel.getByLabel("用途", { exact: true }).fill("撤回的本地编辑");
        await panel.getByRole("button", { name: "放弃修改并返回" }).click();
        await expect(page.getByRole("button", { name: "去采购工作台" })).toBeVisible();
        expect(await state()).toEqual(baseline);
        trace.steps.push({ name: stage, status: 409, code, draftUnchanged: true });
        await shot("lead-withdrawn");
        stage = "unauthorized lead intake counterexample";
        activePage = await browser.newPage();
        observe(activePage);
        await activePage.goto(cfg.origin + "/approvals#/assistant");
        await activePage.locator("#credential").fill("intern");
        const [identity] = await Promise.all([
          activePage.waitForResponse((r) => pathOf(r) === "/v1/workspace/capabilities" && r.ok()),
          activePage.getByRole("button", { name: "进入工作台", exact: true }).click(),
        ]);
        const forbidden = await activePage.request.post(completeHttp.url(), {
          headers: { authorization: identity.request().headers().authorization },
          data: completeHttp.request().postDataJSON(),
        });
        const blocked = await forbidden.json();
        expect(blocked.status).toBe("forbidden");
        expect(JSON.stringify(blocked)).not.toMatch(/traceback|stack trace/i);
        trace.steps.push({ name: stage, status: forbidden.status(), code: blocked.status });
        await shot("intake-forbidden", activePage);
      } else if (cfg.phase === "restore-stock") {
        const headers = { authorization: conversation.request().headers().authorization };
        const current = async () => {
          const result = await page.request.get(cfg.origin + prefix, { headers });
          expect(result.status()).toBe(200);
          return result.json();
        };
        const saveTurn = async (text) => {
          await box.fill(text);
          const [result] = await Promise.all([
            page.waitForResponse((r) => pathOf(r) === prefix + "/turns" && r.request().method() === "POST"),
            send.click(),
          ]);
          const dto = await result.json();
          trace.steps.push({ name: stage, status: result.status(), code: dto.detail });
          expect(result.status()).toBe(200);
          return dto;
        };
        stage = "save a three-seat stock-only draft";
        const target = await saveTurn("人员已定，请采购 3 席 ci-seat，用于研发构建，分配给 emp、peer、lead。只有库存够才办理，否则停止办理。");
        const targetLine = target.requirement_state.lines[0];
        expect(targetLine).toMatchObject({ item_id: "ci-seat", quantity: 3 });
        trace.steps.push({ name: stage, intent: target.requirement_state.intent, reuse: targetLine.reuse ?? targetLine.reuse_mode ?? target.requirement_state.reuse, shortfall: targetLine.shortfall_policy });
        expect(targetLine.reuse ?? targetLine.reuse_mode ?? target.requirement_state.reuse).toBe("required");
        const later = await saveTurn("用途改为日常维护。");
        expect(later.version).toBeGreaterThan(target.version);
        expect(later.requirement_state.purpose).toBe("日常维护");
        await writeFile(path.join(cfg.out, "stock-target-saved.json"), JSON.stringify({ version: target.version }));
        await expect.poll(async () => {
          try {
            await access(path.join(cfg.out, "stock-changed.json"));
            return true;
          } catch (error) {
            if (error.code !== "ENOENT") throw error;
            return false;
          }
        }, { timeout: 45000 }).toBe(true);
        stage = "restore and recheck stock-only condition";
        const option = (await current()).restore_targets.find((entry) => entry.version === target.version);
        expect(option?.target.turn_key).toBeTruthy();
        await page.getByLabel("历史草稿版本").selectOption(option.target.turn_key);
        const [response] = await Promise.all([
          page.waitForResponse((r) => pathOf(r) === prefix + "/procurement-draft/restore"),
          page.getByRole("button", { name: "还原到指定历史版本" }).click(),
        ]);
        expect(response.status()).toBe(200);
        await expect(page.getByRole("status").filter({ hasText: "已重新读取当前采购草稿" })).toBeVisible();
        const restored = await current();
        expect(restored.requirement_state).toMatchObject({
          hard_condition: true, condition_recheck_required: true, purpose: "研发构建",
          lines: [{ item_id: "ci-seat", quantity: 3, reuse: "required", condition_recheck_required: true }],
        });
        const priced = await page.request.post(cfg.origin + prefix + "/procurement-prepare", {
          headers, data: { expected_version: restored.version },
        });
        const blocked = await priced.json();
        trace.steps.push({ name: stage, status: priced.status(), code: blocked.detail ?? blocked.status });
        expect(priced.status()).toBe(200);
        expect(blocked.status).toBe("condition_not_met");
        expect(blocked.lines).toEqual([{ item_id: "ci-seat", quantity: 3, reuse: 2, purchase: 1 }]);
        expect(blocked.request).toBeUndefined();
        expect(blocked.total_cents).toBeUndefined();
        trace.steps.push({ name: "stock rechecked without new quote", available: 2, required: 3 });
        await shot("restored-stock-condition");
      } else if (cfg.phase === "restore-history") {
        stage = "second saved version";
        const work = page.getByRole("button", { name: "去采购工作台" });
        const wbpath = prefix + "/procurement-workspace";
        const accountHeaders = {
          authorization: conversation.request().headers().authorization,
        };
        const read = async () => {
          const response = await page.request.get(cfg.origin + wbpath, {
            headers: accountHeaders,
          });
          expect(response.ok()).toBeTruthy();
          return response.json();
        };
        const v1 = await read();
        expect(v1.draft.lines[0].quantity).toBe(2);
        expect(v1.draft.budget_cents).toBe(20000);
        await work.click();
        const panel = page.locator(".procurement-panel");
        await panel.getByLabel("数量", { exact: true }).fill("3");
        await panel.getByRole("button", { name: "保存并返回" }).click();
        await expect(work).toBeVisible();
        const savedTwo = await read();
        expect(savedTwo.draft.lines[0].quantity).toBe(3);
        await box.fill("人员已定，请采购 3 席 ci-seat，用于研发构建，本次预算最多 300 元，分配给 emp、peer、lead。");
        const [widening] = await Promise.all([
          page.waitForResponse((r) => pathOf(r) === prefix + "/turns" && r.request().method() === "POST"),
          send.click(),
        ]);
        expect(widening.status()).toBe(200);
        await expect(work).toBeVisible();
        const v2 = await read();
        expect(v2.draft.budget_cents).toBe(30000);
        expect(v2.draft.lines[0].quantity).toBe(3);
        expect(v2.version).toBeGreaterThan(v1.version);
        trace.steps.push({ name: stage, v1: v1.version, v2: v2.version });
        stage = "read-only question";
        await page
          .locator("#assistant-input")
          .fill("只读查询：现在的采购草稿有多少席？");
        await Promise.all([
          page.waitForResponse(
            (r) => pathOf(r) === prefix + "/turns" && r.ok(),
          ),
          page.getByRole("button", { name: "发送并查证" }).click(),
        ]);
        const readback = await read();
        expect(readback.draft).toEqual(v2.draft);
        const sessionNow = async () => {
          const resp = await page.request.get(cfg.origin + prefix, {
            headers: accountHeaders,
          });
          expect(resp.ok()).toBeTruthy();
          return resp.json();
        };
        trace.steps.push({
          name: stage,
          draftUnchanged: true,
          conversationVersion: readback.version,
          keys: Object.keys(await sessionNow()),
        });
        const post = async (url, data, headers = accountHeaders) => {
          const response = await page.request.post(cfg.origin + url, { headers, data });
          const result = await response.json();
          trace.steps.push({ name: stage, status: response.status(), code: typeof result.detail === "string" ? result.detail : result.status });
          return { response, result };
        };
        stage = "quote current draft";
        const priced = await post(prefix + "/procurement-prepare", { expected_version: (await sessionNow()).version });
        expect(priced.response.status()).toBe(200);
        expect(priced.result.status).toBe("ready");
        stage = "plan current draft";
        const planned = await post(prefix + "/proposals", {
          proposal_key: await page.evaluate(() => crypto.randomUUID()),
          expected_version: (await sessionNow()).version,
          request: priced.result.request,
        });
        expect(planned.response.status()).toBe(200);
        const proposal = planned.result;
        stage = "confirm current draft";
        const confirmed = await post(prefix + "/confirmations", {
          confirmation_key: await page.evaluate(() => crypto.randomUUID()),
          expected_version: proposal.version, revision: proposal.revision,
          proposal_digest: proposal.proposal_digest,
        });
        expect(confirmed.response.status()).toBe(200);
        const token = confirmed.result.confirmation_id;
        expect(token).toBeTruthy();
        await page.reload();
        await page.locator("#credential").fill(actor);
        await page.getByRole("button", { name: "进入工作台", exact: true }).click();
        stage = "restore from server history";
        const hist = page.getByLabel("历史草稿版本", { exact: false });
        const previous = (await sessionNow()).restore_targets.find((entry) => entry.version === v1.version);
        expect(previous?.target.turn_key).toBeTruthy();
        await hist.selectOption(previous.target.turn_key);
        const [restored] = await Promise.all([
          page.waitForResponse(
            (r) => pathOf(r) === prefix + "/procurement-draft/restore",
          ),
          page.getByRole("button", { name: "还原到指定历史版本" }).click(),
        ]);
        expect(restored.ok()).toBeTruthy();
        const restoredDraft = await read();
        expect(restoredDraft.draft.lines[0].quantity).toBe(2);
        expect(restoredDraft.draft.budget_cents).toBe(
          Math.min(v1.draft.budget_cents, v2.draft.budget_cents),
        );
        await expect(page.getByRole("status").filter({ hasText: "已重新读取当前采购草稿" })).toBeVisible();
        const restoredView = await sessionNow();
        expect(restoredView.current_revision).toBeNull();
        const active = restoredView.requirement_state;
        for (const key of ["topup", "topup_limit", "quotes", "exception_reason", "allocations", "inquiry", "inquiry_record"]) {
          expect(active[key] ?? active.draft?.[key] ?? null).toBeNull();
        }
        const uuid = await page.evaluate(() => crypto.randomUUID());
        stage = "reject old confirmation";
        const rejected = await post(prefix + "/submissions", { confirmation_id: token }, { ...accountHeaders, "Idempotency-Key": uuid });
        expect(rejected.response.status()).toBe(409);
        expect(rejected.result.detail).toBe("assistant_proposal_stale_or_expired");
        trace.steps.push({ name: stage, keyDigest: hash(uuid).slice(0, 12) });
        await shot("restored-history");
      } else if (cfg.phase.startsWith("workspace-")) {
        const work = page.getByRole("button", { name: /去采购工作台/ });
        await work.click();
        const panel = page.locator(".procurement-panel");
        const purpose = panel.getByLabel("用途", { exact: true });
        await expect(purpose).toHaveValue("研发构建");
        if (cfg.phase === "workspace-reset") {
          stage = "local draft reset";
          await purpose.fill("临时编辑，用后丢弃");
          const writes = [];
          const observe = (r) => {
            if (!["GET", "HEAD", "OPTIONS"].includes(r.method()))
              writes.push(safePath(r.url()));
          };
          page.on("request", observe);
          await panel.getByRole("button", { name: "放弃修改并返回" }).click();
          await expect(
            page.getByRole("button", { name: "去采购工作台" }),
          ).toBeVisible();
          await page.getByRole("button", { name: "去采购工作台" }).click();
          await expect(purpose).toHaveValue("研发构建");
          page.off("request", observe);
          expect(writes).toEqual([]);
          trace.steps.push({ name: stage, writes: 0 });
          stage = "choose saved append item";
          await panel.getByRole("button", { name: "放弃修改并返回" }).click();
          await box.fill("还可以再买 1 席别的商品吗？");
          const waitTurn = () => page.waitForResponse((r) => pathOf(r) === prefix + "/turns" && r.request().method() === "POST");
          const [question] = await Promise.all([waitTurn(), send.click()]);
          expect(question.status()).toBe(200);
          const ask = page.locator(".suggest[data-ask-type=item]").filter({ hasText: /商品/ });
          if (!(await ask.isVisible())) await page.getByTestId("assistant-open-draft").click();
          await expect(ask.getByRole("button").first()).toBeEnabled();
          const count = calls.filter((r) => pathOf(r) === prefix + "/turns" && r.request().method() === "POST").length;
          const [appended] = await Promise.all([waitTurn(), ask.getByRole("button").first().click()]);
          expect(appended.status()).toBe(200);
          expect((await appended.json()).version).toBe((await question.json()).version + 1);
          expect(calls.filter((r) => pathOf(r) === prefix + "/turns" && r.request().method() === "POST")).toHaveLength(count + 1);
          trace.steps.push({ name: stage, writes: 1, status: appended.status() });
        } else if (["workspace-successor", "workspace-submit-first", "workspace-discard-first"].includes(cfg.phase)) {
          stage = "submit original and create successor draft";
          await panel.getByRole("button", { name: "获取可信报价" }).click();
          const [submitted] = await Promise.all([
            page.waitForResponse(
              (r) => pathOf(r) === prefix + "/procurement-workspace/submit",
            ),
            panel.getByRole("button", { name: "确认报价并提交" }).click(),
          ]);
          expect(submitted.ok()).toBeTruthy();
          const dto = await submitted.json(),
            root = dto.id ?? dto.request_ref?.id;
          expect(root).toBeTruthy();
          await page.evaluate((s) => {
            location.hash = "/assistant/" + s;
          }, sid);
          const input = page.locator("#assistant-input");
          const append = async (text) => {
            await input.fill(text);
            const [response] = await Promise.all([
              page.waitForResponse((r) => pathOf(r) === prefix + "/turns"),
              page.getByRole("button", { name: "发送并查证" }).click(),
            ]);
            expect(response.ok()).toBeTruthy();
            return response.json();
          };
          await append("把这张原采购申请修改为3席 ci-seat，其他条件不变");
          const restart = page.getByRole("button", { name: "重新起草修订" });
          if (await restart.isVisible()) {
            await restart
              .locator("xpath=ancestor::form[1]")
              .getByRole("spinbutton")
              .fill("3");
            await restart.click();
          }
          const snapshot = async () => {
            const r = await page.request.get(cfg.origin + prefix, {
              headers: { authorization: conversation.request().headers().authorization },
            });
            expect(r.status()).toBe(200);
            return r.json();
          };
          const discard = page.getByRole("button", { name: "放弃本会话修订草稿", exact: true });
          await expect(discard).toBeVisible();
          const successor = (await snapshot()).active_successor;
          expect(successor?.source_request_id).toBe(root);
          await append("这张原单当前是什么状态？");
          await expect(discard).toBeVisible();
          expect((await snapshot()).active_successor?.draft_turn_key).toBe(successor.draft_turn_key);
          await followupBoundary(page, prefix, root);
          const headers = { authorization: conversation.request().headers().authorization };
          const post = async (endpoint, data, key) => {
            const response = await page.request.post(cfg.origin + endpoint, {
              headers: { ...headers, ...(key ? { "Idempotency-Key": key } : {}) }, data,
            });
            const result = await response.json();
            trace.steps.push({ name: stage, path: safePath(cfg.origin + endpoint), status: response.status(),
              code: typeof result.detail === "string" ? result.detail : undefined,
              keyDigest: key && hash(key).slice(0, 12) });
            return { response, result };
          };
          const uuid = () => page.evaluate(() => crypto.randomUUID());
          const revision = async () => {
            const quote = await post("/v1/procurement/quote", { item_id: "ci-seat", quantity: 1 });
            expect(quote.response.status()).toBe(200);
            return { text: "重新确认工具", purpose: "修订同一需求", expected_total_cents: 5500,
              lines: [{ item_id: "ci-seat", quantity: 1, quote: quote.result.quote }] };
          };
          let formal, confirmation;
          if (cfg.phase === "workspace-submit-first") {
            stage = "independent revision commits while discard control is open";
            formal = await post(`/v1/procurement/requests/${root}/revise`, await revision(), await uuid());
            expect(formal.response.ok()).toBeTruthy();
            expect(formal.result.id).toBeTruthy();
          } else if (cfg.phase === "workspace-discard-first") {
            stage = "prepare a confirmation on the successor being discarded";
            const state = await snapshot();
            const activeTurn = state.turns.find((entry) => entry.turn_key === successor.draft_turn_key);
            const draft = activeTurn?.revision_draft;
            expect(draft?.payment_proof).toBeTruthy();
            const saved = await post(prefix + "/turns", {
              expected_version: state.version, turn_key: await uuid(),
              content: "已明确采购使用人、商品与数量，准备新方案",
              facts: { procurement_draft: JSON.stringify({ revision_of: root, payment_proof: draft.payment_proof,
                purpose: "修订同一需求", lines: [{ item_id: "ci-seat", quantity: 3, assignee_ids: [] }] }) },
            });
            expect(saved.response.status()).toBe(200);
            const planned = await post(prefix + "/proposals", {
              proposal_key: await uuid(), expected_version: saved.result.version,
              request: { ...await revision(), revision_of: root, payment_proof: draft.payment_proof },
            });
            expect(planned.response.status()).toBe(200);
            const proposal = planned.result;
            const checked = await post(prefix + "/confirmations", {
              confirmation_key: await uuid(), expected_version: proposal.version,
              revision: proposal.revision, proposal_digest: proposal.proposal_digest,
            });
            expect(checked.response.status()).toBe(200);
            confirmation = checked.result.confirmation_id;
            await page.reload();
            await page.locator("#credential").fill(actor);
            await page.getByRole("button", { name: "进入工作台" }).click();
            await expect(discard).toBeVisible();
          }
          stage = "discard successor in the browser";
          const discarding = page.waitForResponse(
            (r) =>
              pathOf(r) === prefix + "/procurement-successor-draft/discard",
          );
          await discard.click();
          const confirm = page.getByRole("button", { name: /确认放弃/ });
          if (await confirm.isVisible()) await confirm.click();
          const discarded = await discarding;
          if (formal) {
            const error = await discarded.json();
            const ref = { kind: "approval", id: formal.result.id };
            expect(discarded.status()).toBe(409);
            expect(error.detail).toBe("assistant_successor_already_submitted");
            expect(error.request_ref).toEqual(ref);
            expect(error.recovery?.request_ref).toEqual(ref);
            await expect(page.getByText("该修订已正式办理，未放弃草稿。", { exact: true })).toBeVisible();
            const link = page.getByRole("link", { name: "查看已办理的申请", exact: true });
            await expect(link).toHaveAttribute("href", new RegExp(`${ref.id}$`));
            expect((await snapshot()).successor_discarded_since_version ?? 0).toBe(0);
            trace.steps.push({ name: stage, status: 409, code: error.detail,
              requestDigest: hash(ref.id).slice(0, 12), matchingRecoveryRef: true });
            await shot("discard-conflict-successor-link");
          } else {
            expect(discarded.ok()).toBeTruthy();
          }
          if (confirmation) {
            stage = "old assistant confirmation loses to discard";
            const rejected = await post(prefix + "/submissions", { confirmation_id: confirmation }, await uuid());
            expect(rejected.response.status()).toBe(409);
            expect(rejected.result.detail).toBe("assistant_proposal_stale_or_expired");
            expect((await snapshot()).current_revision).toBeNull();
          }
          if (!formal) {
          await page.reload();
          await page.locator("#credential").fill(actor);
          await page.getByRole("button", { name: "进入工作台" }).click();
          await expect(input).toBeVisible();
          await expect(discard).toHaveCount(0);
          const cleared = await snapshot();
          expect(cleared.active_successor).toBeNull();
          expect(cleared.successor_discarded_since_version).toBeGreaterThan(0);
          const sidebar = page.getByRole("region", { name: "会话区" });
          await sidebar.getByRole("button", { name: "新办理" }).click();
          await expect(page).not.toHaveURL(/#\/assistant\/[^/]+$/);
          await sidebar.getByRole("button", { name: new RegExp(sid.slice(0, 8)) }).click();
          await expect(page).toHaveURL(new RegExp(`${sid}$`));
          await expect(page.getByText("本会话没有活动修订草稿。")).toBeVisible();
          expect((await snapshot()).active_successor).toBeNull();
          await expect(discard).toHaveCount(0);
          const original = await page.request.get(
            cfg.origin + "/v1/approval-requests/" + root,
            {
              headers: {
                authorization: conversation.request().headers().authorization,
              },
            },
          );
          expect(original.ok()).toBeTruthy();
          expect((await original.json()).status).toBe("awaiting_approval");
          await shot("discarded-after-reload");
          if (confirmation) {
            stage = "independent workspace revision after discard";
            const independent = await post(`/v1/procurement/requests/${root}/revise`, await revision(), await uuid());
            expect(independent.response.ok()).toBeTruthy();
            const independentDetail = await page.request.get(cfg.origin + `/v1/approval-requests/${independent.result.id}`, { headers });
            expect(independentDetail.status()).toBe(200);
            expect((await independentDetail.json()).status).toBe("awaiting_approval");
            expect((await snapshot()).active_successor).toBeNull();
            trace.steps.push({ name: stage, status: 200, requestDigest: hash(independent.result.id).slice(0, 12) });
          }
          }
        } else {
          stage = "quote and lose submit response";
          await panel
            .getByRole("button", { name: "获取可信报价", exact: true })
            .click();
          const submit = panel.getByRole("button", {
            name: "确认报价并提交",
            exact: true,
          });
          await expect(submit).toBeEnabled();
          const submitPath = prefix + "/procurement-workspace/submit";
          let lost, key, bodyHash;
          const committed = new Promise((resolve) => {
            lost = resolve;
          });
          await page.route(
            "**" + submitPath,
            async (route) => {
              const req = route.request();
              key = req.headers()["idempotency-key"];
              bodyHash = hash(req.postDataBuffer());
              if (
                cfg.phase === "workspace-recovery" ||
                cfg.phase === "workspace-switch"
              ) {
                const upstream = await route.fetch();
                if (upstream.status() !== 200) {
                  await route.fulfill({ response: upstream });
                  lost(null);
                  return;
                }
                const response = await upstream.json();
                await route.abort("connectionclosed");
                lost(response);
              } else {
                await route.abort("connectionclosed");
                lost(null);
              }
            },
            { times: 1 },
          );
          await submit.click();
          const proof = await committed;
          if (cfg.phase === "workspace-recovery") expect(proof).toBeTruthy();
          expect(key).toBeTruthy();
          const scoped = await page.evaluate(() =>
            Object.keys(sessionStorage).map((k) => [
              k,
              sessionStorage.getItem(k),
            ]),
          );
          expect(
            scoped.some(([k, v]) => k.includes(sid) && v.includes(key)),
          ).toBeTruthy();
          stage = "reload and lookup";
          if (cfg.phase === "workspace-switch") {
            expect(proof).toBeTruthy();
            const boundary = calls.length;
            await page.reload();
            await page.locator("#credential").fill("peer");
            await page.getByRole("button", { name: "进入工作台" }).click();
            await expect(
              page.getByRole("button", { name: "退出" }),
            ).toBeVisible();
            await expect(
              page.getByRole("button", { name: /重试原提交|按原.*重试/ }),
            ).toHaveCount(0);
            await expect(page.locator("body")).not.toContainText("研发构建");
            const lookupCalls = calls
              .slice(boundary)
              .filter(
                (r) =>
                  r.request().method() === "POST" &&
                  pathOf(r) === submitPath + "/lookup",
              );
            expect(lookupCalls).toHaveLength(0);
            trace.steps.push({
              name: "other account",
              lookups: lookupCalls.length,
            });
          } else {
            const looking = page.waitForResponse(
              (r) =>
                pathOf(r) === submitPath + "/lookup" &&
                r.request().method() === "POST",
              { timeout: 20000 },
            );
            await page.reload();
            await page.locator("#credential").fill(actor);
            await page
              .getByRole("button", { name: "进入工作台", exact: true })
              .click();
            const lookup = await looking;
            expect(lookup.request().headers()["idempotency-key"]).toBe(key);
            expect(hash(lookup.request().postDataBuffer())).toBe(bodyHash);
            expect(lookup.status()).toBe(proof ? 200 : 404);
            trace.steps.push({
              name: stage,
              keyDigest: hash(key).slice(0, 12),
              status: lookup.status(),
            });
            if (proof) {
              const result = await lookup.json();
              expect(result.id ?? result.request_ref?.id).toBe(
                proof.id ?? proof.request_ref?.id,
              );
              await expect(page.locator("body")).toContainText(
                result.id ?? result.request_ref.id,
              );
            } else {
              expect(JSON.stringify(await lookup.json())).toContain(
                "assistant_procurement_workspace_submit_not_committed",
              );
              const [retry] = await Promise.all([
                page.waitForResponse((r) => pathOf(r) === submitPath),
                page
                  .getByRole("button", {
                    name: /重试原提交|按原.*重试|以原.*重试/,
                  })
                  .click(),
              ]);
              expect(retry.request().headers()["idempotency-key"]).toBe(key);
              expect(hash(retry.request().postDataBuffer())).toBe(bodyHash);
              expect(retry.ok()).toBeTruthy();
            }
          }
        }
        await shot("workspace-result");
      } else {
        await shot("first-turn");
        stage = "lead second turn";
        const more = "现在这份草稿的预算是多少？";
        await box.fill(more);
        const [turn] = await Promise.all([
          page.waitForResponse(
            (r) =>
              r.request().method() === "POST" &&
              pathOf(r) === prefix + "/turns",
          ),
          send.click(),
        ]);
        expect(turn.status()).toBe(200);
        await expect(
          page.getByText(more, { exact: true }).last(),
        ).toBeVisible();
        expect(
          calls.filter(
            (r) =>
              r.request().method() === "POST" &&
              pathOf(r) === "/v1/assistant/conversations",
          ),
        ).toHaveLength(1);
        expect(
          calls.filter(
            (r) =>
              r.request().method() === "POST" &&
              pathOf(r) === prefix + "/turns",
          ),
        ).toHaveLength(2);
        expect(new URL(page.url()).hash).toBe("#/assistant/" + sid);
        await shot("second-turn");
      }
    }
  }
  trace.passed = true;
} catch (err) {
  trace.failedAt = stage;
  trace.error = String(err).split("\n").slice(0, 4).join("\n").slice(0, 500);
  trace.statusText = await activePage
    .locator("[role=status]:visible,[role=alert]:visible")
    .allTextContents();
  trace.links = await activePage.locator("a:visible").allTextContents();
  trace.controls = await activePage.locator("button:visible").allTextContents();
  trace.inputs = await activePage
    .locator("textarea:visible,input:visible")
    .evaluateAll((es) =>
      es.map((e) => ({ id: e.id, type: e.type, placeholder: e.placeholder })),
    );
  await shot("failure", activePage);
  process.exitCode = 1;
} finally {
  await writeFile(
    path.join(cfg.out, "timeline.json"),
    JSON.stringify(trace, null, 2),
  );
  await browser.close();
}
