import { chromium, expect } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import path from "node:path";

// Deterministic UI acceptance against simulated responses; no business API writes.
const url =
  process.env.CASEFLOW_BROWSER_URL || "http://127.0.0.1:5173/approval-assets/";
const output = path.resolve("tmp/workspace");
await mkdir(output, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  channel: process.platform === "win32" ? "msedge" : undefined,
});
const rows = [];
const makeRow = (
  id,
  requester,
  role,
  status = "awaiting_approval",
  execution,
) => ({
  id,
  requester,
  status,
  plan_hash: "a".repeat(64),
  expires_at: "2099-12-31T09:00:00Z",
  expired: false,
  executable: true,
  decision:
    status === "approved_ready"
      ? {
          actor: "wang.qi",
          decision: "approve",
          reason: "资源范围已确认",
          decided_at: "2026-10-25T01:00:00Z",
        }
      : undefined,
  execution,
  snapshot: {
    facts: {
      role,
      employees: [{ name: "演示员工", username: "demo-user" }],
      start_date: "2026-10-26",
      end_date: "2026-12-31",
      repo_id: "frontend-team",
      project_id: "onboarding",
      email_domain: "example.com",
      permission: "read",
    },
    plan: {
      warnings: [
        "入职日期和权限截止日期为计划约束，当前系统不会自动定时开通或回收权限。",
      ],
      steps: [
        "identity.create_user",
        "identity.create_mailbox",
        "code.invite_member",
        "ticket.create_ticket",
      ].map((operation, i) => ({
        id: `step-${i}`,
        operation,
        risk: i === 0 ? "medium" : "low",
        depends_on: i ? [`step-${i - 1}`] : [],
        rollback: "失败时核对已完成操作，按批准范围撤销。",
      })),
    },
    preview: { steps: [] },
    evidence: [
      {
        chunk_id: "policy-1",
        citation: "员工入职管理规范 · 账号与权限",
        quote: "员工账号应按岗位职责配置最小必要权限，并经主管批准。",
      },
    ],
  },
});
rows.push(
  makeRow("a01-pending", "chen.lin", "前端开发实习生"),
  makeRow("a02-review", "li.xia", "产品设计"),
  makeRow("a03-ready", "chen.lin", "后端开发", "approved_ready"),
  makeRow("a04-done", "chen.lin", "数据分析", "approved_ready", {
    status: "succeeded",
    steps: [],
  }),
  makeRow("a05-attention", "sun.wei", "测试工程师", "approved_ready", {
    status: "human_required",
    steps: [],
  }),
);
const errors = [];
let submissions = 0;
const previewInputs = [];
let conversationPlan;
try {
  const page = await browser.newPage({
    viewport: { width: 1440, height: 1050 },
  });
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/v1/**", async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    const actor = request.headers().authorization?.includes("employee-demo")
      ? "employee"
      : "chen.lin";
    const item = rows.find((row) => pathname.split("/").includes(row.id));
    let body;
    if (pathname.endsWith("/identity"))
      body = {
        id: actor,
        role: actor === "employee" ? "employee" : "manager",
        tenant: "演示组织",
        can_create: actor !== "employee",
        can_review: actor !== "employee",
        can_execute: actor !== "employee",
        can_reconcile: false,
        can_resolve: false,
      };
    else if (pathname.endsWith("/organization/context"))
      body = {
        defaults: {
          email_domain: "example.com",
          repo_id: "frontend-team",
          project_id: "onboarding",
        },
      };
    else if (pathname.endsWith("/preferences")) body = { items: [] };
    else if (pathname === "/v1/plans/preview") {
      const input = request.postDataJSON();
      previewInputs.push(input);
      if (!input.followups?.length)
        body = {
          status: "clarify",
          facts: {
            role: "前端",
            quantity: 1,
            start_date: "2026-10-26",
            end_date: "2026-12-31",
          },
          questions: [
            "请提供员工姓名和账号名，例如张三(zhangsan)。",
            "请提供邮箱域、代码仓库、工单项目和权限。",
          ],
        };
      else {
        conversationPlan = structuredClone(
          makeRow("preview", actor, "前端").snapshot,
        );
        conversationPlan.facts.employees = [
          { name: "[PERSON_1]", username: "[ACCOUNT_1]" },
        ];
        conversationPlan.preview = {
          ok: true,
          dry_run: true,
          steps: conversationPlan.plan.steps.map((s) => ({
            step_id: s.id,
            status: "ok",
          })),
        };
        body = { ...conversationPlan, status: "awaiting_approval" };
      }
    } else if (pathname.endsWith("/background")) body = { job: null };
    else if (pathname.endsWith("/reconciliation"))
      body = { status: "not_required", events: [] };
    else if (pathname.endsWith("/decision")) {
      const choice = request.postDataJSON();
      item.status =
        choice.decision === "approve" ? "approved_ready" : "rejected";
      item.decision = {
        ...choice,
        actor,
        decided_at: new Date().toISOString(),
      };
      body = item;
    } else if (pathname.endsWith("/execute")) {
      item.execution = {
        status: "succeeded",
        steps: item.snapshot.plan.steps.map((s) => ({
          step_id: s.id,
          status: "succeeded",
          attempts: 1,
        })),
      };
      body = item.execution;
    } else if (
      pathname === "/v1/approval-requests" &&
      request.method() === "POST"
    ) {
      submissions++;
      const input = request.postDataJSON();
      body = makeRow(
        input.followups?.length ? "a07-dialogue" : "a06-created",
        actor,
        input.facts.role,
      );
      if (input.followups?.length) {
        expect(input.text).toBe(previewInputs.at(-1).text);
        expect(input.followups).toEqual(previewInputs.at(-1).followups);
        expect(input.facts).toEqual({});
        body.snapshot = conversationPlan;
      } else body.snapshot.facts = input.facts;
      rows.unshift(body);
    } else if (item) body = item;
    else
      body = {
        items: (actor === "employee"
          ? rows.filter((r) => r.requester === actor)
          : rows
        ).map(({ snapshot, ...row }) => ({
          ...row,
          summary: {
            role: snapshot.facts.role,
            employee_count: snapshot.facts.employees.length,
            repo_id: snapshot.facts.repo_id,
            project_id: snapshot.facts.project_id,
          },
        })),
      };
    await route.fulfill({ json: body });
  });
  const shot = async (name) => {
    await page.evaluate(() => scrollTo(0, 0));
    await page.screenshot({
      path: path.join(output, name + ".png"),
      fullPage: true,
    });
  };
  const noOverflow = async (name) => {
    const widths = await page.evaluate(() => ({
      content: document.documentElement.scrollWidth,
      viewport: innerWidth,
    }));
    if (widths.content > widths.viewport)
      throw new Error(`${name}: horizontal overflow ${JSON.stringify(widths)}`);
  };
  await page.goto(url);
  await shot("login-desktop");
  await page.getByLabel("工作访问码").fill("reviewer-demo");
  await page.getByRole("button", { name: "进入工作台", exact: true }).click();
  await expect(page.locator(".request-item")).toHaveCount(5);
  await expect(
    page.getByRole("heading", { name: "说说你要办什么" }),
  ).toBeVisible();
  await shot("dashboard-desktop");
  await expect(
    page.getByLabel("你想办理什么？", { exact: true }),
  ).toBeVisible();
  await page
    .getByLabel("你想办理什么？", { exact: true })
    .fill("下周一来 1 个实习生，做前端的，权限给到年底。帮忙准备入职环境。");
  await page.getByRole("button", { name: "生成办事计划", exact: true }).click();
  await expect(page.locator(".clarification-questions")).toContainText(
    "请提供员工姓名",
  );
  expect(submissions).toBe(0);
  await page
    .getByLabel("补充或修改需求", { exact: true })
    .fill(
      "张三(zhangsan)，邮箱域 example.com，仓库 frontend-team，项目 onboarding，权限 read。",
    );
  await page
    .getByRole("button", { name: "发送补充并更新计划", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "确认计划并提交审批", exact: true }),
  ).toBeEnabled();
  await expect(page.locator(".dry-run-result")).toHaveCount(4);
  expect(submissions).toBe(0);
  await page.getByLabel("补充或修改需求", { exact: true }).fill("还在修改");
  await expect(
    page.getByRole("button", { name: "确认计划并提交审批", exact: true }),
  ).toBeDisabled();
  await page.getByLabel("补充或修改需求", { exact: true }).fill("");
  await shot("conversation-desktop");
  await page.setViewportSize({ width: 390, height: 844 });
  await noOverflow("mobile conversation");
  await shot("conversation-mobile");
  await page
    .getByRole("button", { name: "确认计划并提交审批", exact: true })
    .click();
  await expect(page.locator(".next-action")).toContainText("待审批");
  await page.setViewportSize({ width: 1440, height: 1050 });
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("button", { name: /待我审批/ })
    .click();
  await expect(page.locator(".request-item")).toHaveCount(1);
  await page.getByRole("textbox", { name: "搜索申请" }).fill("missing-value");
  await expect(page.getByText("没有找到匹配的申请")).toBeVisible();
  await page.getByRole("button", { name: "清除筛选", exact: true }).click();
  await page.locator(".request-item").click();
  await expect(
    page.getByRole("button", { name: "拒绝并记录理由", exact: true }),
  ).toBeDisabled();
  await page.getByText("查看操作明细、预演与制度依据", { exact: true }).click();
  await page.getByText("制度依据与授权记录", { exact: true }).click();
  await expect(page.locator("blockquote")).toContainText("最小必要权限");
  await page.getByText("查看操作明细、预演与制度依据", { exact: true }).click();
  await shot("review-desktop");
  await page.getByRole("button", { name: "批准计划", exact: true }).click();
  await page.getByRole("button", { name: "开始办理", exact: true }).click();
  await expect(page.locator(".next-action")).toContainText("已完成");
  await expect(
    page.getByRole("button", { name: "开始办理", exact: true }),
  ).toHaveCount(0);
  await page.goBack();
  await expect(
    page.getByRole("heading", { name: "待我审批", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "发起申请", exact: true })
    .first()
    .click();
  await page
    .getByRole("button", { name: "使用表单填写", exact: false })
    .click();
  await page.getByRole("button", { name: "下一步", exact: true }).click();
  await expect(page.getByText("请填写员工姓名", { exact: true })).toBeVisible();
  await page.getByLabel("员工姓名").fill("张三");
  await page.getByLabel("账号名", { exact: false }).fill("zhangsan");
  await page.getByLabel("岗位或团队").fill("前端开发实习生");
  await page.getByLabel("入职日期").fill("2026-10-26");
  await page.getByLabel("权限截止日期").fill("2026-12-31");
  await shot("form-desktop");
  await page.getByRole("button", { name: "下一步", exact: true }).click();
  await page
    .getByRole("button", { name: "使用我的组织资料", exact: true })
    .click();
  await expect(page.getByLabel("代码仓库标识")).toHaveValue("frontend-team");
  await page.setViewportSize({ width: 390, height: 844 });
  await noOverflow("mobile form");
  await shot("form-mobile");
  await page.getByRole("button", { name: "下一步", exact: true }).click();
  await expect(page.locator(".review-person")).toContainText(
    "zhangsan@example.com",
  );
  await page
    .getByRole("button", { name: "检查并提交审批", exact: true })
    .click();
  await expect(page.locator(".next-action")).toContainText("待审批");
  await expect(
    page.getByRole("button", { name: "批准计划", exact: true }),
  ).toHaveCount(0);
  await noOverflow("mobile detail");
  await shot("detail-mobile");
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("button", { name: "首页", exact: true })
    .click();
  await noOverflow("mobile dashboard");
  await shot("dashboard-mobile");
  await page.getByRole("button", { name: "退出", exact: true }).click();
  await noOverflow("mobile login");
  await shot("login-mobile");
  await page.getByLabel("工作访问码").fill("employee-demo");
  await page.getByRole("button", { name: "进入工作台", exact: true }).click();
  await expect(
    page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("button", { name: /待我审批/ }),
  ).toHaveCount(0);
  await expect(page.locator(".list-empty")).toContainText("还没有申请");
  expect(
    await page.evaluate(() => localStorage.length + sessionStorage.length),
  ).toBe(0);
  expect(submissions).toBe(2);
  expect(errors).toEqual([]);
  console.log(
    "Workspace browser passed: natural language entry, clarification, preview, explicit confirmation, role-specific queues, search, approval/execution, form validation/defaults/submission, history, desktop/mobile, logout; simulated API, no business writes.",
  );
  console.log("Screenshots: " + output);
} finally {
  await browser.close();
}
