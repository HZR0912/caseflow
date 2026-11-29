// Actual Edge interactions, no business response interception or substitution.
import { createRequire } from 'node:module';
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
const require = createRequire(path.resolve('apps/web/package.json'));
const {chromium, expect: baseExpect} = require('@playwright/test');
const expect = baseExpect.configure({timeout:30000});
const config = JSON.parse(process.env.CASEFLOW_D5_BROWSER);
await mkdir(config.output, {recursive:true});
const browser = await chromium.launch({headless:true, channel:process.platform === 'win32' ? 'msedge':undefined});
const page = await browser.newPage({viewport:{width:config.mobile ? 390:1440,height:1000}});
const report = {action:config.action, result:'running', requests:[],errors:[]};
page.on('pageerror',e=>report.errors.push(String(e)));
page.on('response',r=>{const u=new URL(r.url()); if(u.pathname.startsWith('/v1/'))report.requests.push({path:u.pathname,method:r.request().method(),status:r.status()});});
// r6 (2026-11-12): the business form is a collapsed fallback inside the conversation.
// Open it before using its fields; the component can remount while the page settles.
async function openForm(scope) {
  const form = scope.locator("details.form-fallback").first();
  await expect(async () => {
    if (!(await form.evaluate((e) => e.open, null, { timeout: 2000 })))
      await form.locator("summary").first().click({ timeout: 2000 });
    expect(await form.evaluate((e) => e.open, null, { timeout: 2000 })).toBe(true);
  }).toPass({ timeout: 30000 });
}
async function login() {
  await page.locator('#credential').fill(config.actor || 'hr');
  await page.locator('.login-submit').click();
}
try {
  await page.goto(config.baseUrl+'/approvals'+(config.hash || ''));
  await login();
  if (config.action === 'denied') {
    await expect(page.getByRole('alert')).toBeVisible();
    expect(report.requests.some(r=>r.path.includes('/assistant/conversations/') && [403,404].includes(r.status))).toBe(true);
    await expect(page.getByLabel('入职方案编辑')).toHaveCount(0);
  } else if(config.action === 'approve') {
    await expect(page.locator('article.detail-page')).toBeVisible();
    await expect(page.getByRole('heading',{name:/阶段审批/})).toBeVisible();
    await page.locator('.action-panel textarea').fill('D5 真实页面独立职责审批');
    for(let attempt=0;attempt<3;attempt++) {
      const pending=page.waitForResponse(r=>r.url().endsWith('/decision')&&r.request().method()==='POST');
      await page.getByRole('button',{name:/批准计划|主管业务确认|本关资源批准|财务付款批准|安全授权批准|HR 人事确认|职责交接确认|权限回收确认|源岗位权限处理确认|目标部门新增权限确认|席位解绑确认|账号停用确认|最小差异恢复确认/ }).click();
      const response=await pending;
      const body=await response.json();
      if(response.status()===409 && body.detail==='approval_busy_retry' && attempt<2) {
        await page.getByRole('button',{name:'重新读取进度',exact:true}).click();
        await expect(page.getByRole('alert')).toHaveCount(0);
        continue;
      }
      expect(response.status(),JSON.stringify(body)).toBe(200);
      report.approval=body; break;
    }
    expect(report.approval).toBeTruthy();
  } else {
    const assistantSwitch=page.getByRole('button',{name:'办事助手',exact:true});
    await expect(assistantSwitch).toBeEnabled();
    if(await assistantSwitch.getAttribute('aria-pressed')!=='true') await assistantSwitch.click();
    if(config.hash && new URL(page.url()).hash!==config.hash) await page.evaluate(hash=>location.hash=hash,config.hash);
    await expect(page.getByRole('button',{name:'重新读取',exact:true})).toBeEnabled();
    if(config.action==='continue_onboarding') {
      await page.getByLabel('业务类型').locator('[data-business="onboarding"]').click();
      await page.getByRole('button',{name:'新建办理会话',exact:true}).click();
      const notice=page.getByLabel('未办完申请');
      await expect(notice).toBeVisible();
      const resumeBtn=notice.getByRole('button',{name:'接着办剩余部分',exact:true});
      await expect(resumeBtn).toBeVisible();
      await resumeBtn.click();
      const edit=page.getByLabel('入职方案编辑');
      await expect(edit.locator('details.form-fallback').first()).toHaveJSProperty('open',true);
      await expect(edit).toContainText('保留已办成的 3 项，本次只办剩余部分');
      await expect(edit.getByLabel('继续原入职补正')).toHaveValue(config.correctionId);
      const proposed=page.waitForResponse(r=>r.url().endsWith('/proposals')&&r.request().method()==='POST');
      const drafted=page.waitForResponse(r=>r.url().endsWith('/turns')&&r.request().method()==='POST');
      await edit.getByRole('button',{name:'核对依据并预演入职方案',exact:true}).click();
      const res=await proposed;
      report.proposal_status=res.status();
      expect(res.status(),await res.text()).toBe(200);
      const input=res.request().postDataJSON();
      expect(input.correction_id).toBe(config.correctionId);
      report.proposal=await res.json();
      await drafted;
      await expect(page.getByLabel('方案区')).toContainText('原入职预演已完成',{timeout:45000});
      await expect(page.getByRole('button',{name:'确认并提交',exact:true})).toBeEnabled();
      report.hash=new URL(page.url()).hash;
    } else if(config.action==='prepare' || config.action==='batch' || config.action==='hr_change' || config.action==='model_suggest' || config.action==='prepare_model') {
      if(!config.hash) {
        await page.getByLabel('业务类型').locator('[data-business="onboarding"]').click();
        await page.getByRole('button',{name:'新建办理会话',exact:true}).click();
      }
      if(config.action!=='prepare_model') {
      await page.getByLabel('描述需求').fill(config.goal || '请依据已确认人事记录办理入职与岗位资源');
      const saved=page.waitForResponse(r=>r.url().endsWith('/turns')&&r.request().method()==='POST');
      await page.getByRole('button',{name:'保存本轮需求',exact:true}).click();
      const savedResponse=await saved; expect(savedResponse.status(),await savedResponse.text()).toBe(200);
      }
      await expect(page.getByRole('button',{name:'重新读取',exact:true})).toBeEnabled();
      if(config.action==='model_suggest') {
        const pending=page.waitForResponse(r=>r.url().endsWith('/runs')&&r.request().method()==='POST');
        await page.getByRole('button',{name:'查证本轮需求',exact:true}).click();
        const res=await pending;
        expect(res.status()).toBe(200); report.model_run=await res.json();
        expect(report.model_run.mode).toBe('model');
        expect(report.model_run.status,JSON.stringify(report.model_run)).toBe('completed');
        await expect(page.getByLabel('查证结果')).toContainText('查证完成');
        expect(report.requests.some(r=>/\/(proposals|confirmations|submissions)$/.test(r.path)&&r.method==='POST')).toBe(false);
        report.hash=new URL(page.url()).hash;
      } else {
      const edit=page.getByLabel('入职方案编辑');
      // r6: open the fallback form, then act; retried because the editor remounts after each reload.
      const inForm=async(action)=>expect(async()=>{await openForm(edit);await action();}).toPass({timeout:30000});
      await openForm(edit);
      await expect(edit.getByLabel('确认入职人员')).toBeVisible();
      if(config.action==='prepare_model') {
        const selection=await edit.getByLabel('确认入职人员').evaluate(e=>Array.from(e.selectedOptions).map(o=>o.value));
        const products=await edit.getByLabel('附带采购商品').evaluate(e=>Array.from(e.selectedOptions).map(o=>o.value));
        expect(selection).toEqual(config.modelPeople);
        expect(products.sort()).toEqual([...config.modelItems].sort());
        await expect(edit.getByLabel('模型建议关联')).toContainText(config.modelTurn);
        report.model_to_form={person_ids:selection,item_ids:products,turn_key:config.modelTurn,fields_overwritten_by_test:[]};
      } else {
      await inForm(()=>edit.getByLabel('确认入职人员').selectOption(config.people || ['emp'],{timeout:3000}));
      if(config.action==='hr_change') {
        for (const name of ['以当前 HR 身份确认所选人事日期与岗位','确认岗位模板变更（影响同岗人员）']) {
          const updated=page.waitForResponse(r=>r.url().includes('/v1/onboarding/')&&r.request().method()==='PUT');
          await inForm(()=>edit.getByRole('button',{name,exact:true}).click({timeout:3000}));
          const response=await updated; expect(response.status(),await response.text()).toBe(200);
          await expect(edit.getByRole('button',{name,exact:true})).toHaveCount(0);
          await inForm(()=>edit.getByLabel('确认入职人员').selectOption(config.people || ['emp'],{timeout:3000}));
        }
        await expect(edit).toContainText('人事 v2 / 岗位模板 v2');
      }
      await openForm(edit);
      await edit.getByLabel('入职采购用途').fill(config.purpose || '岗位开发与设计工具');
      if(config.correctionId) await edit.getByLabel('继续原入职补正').selectOption(config.correctionId);
      if(config.items) await edit.getByLabel('附带采购商品').selectOption(config.items);
      }
      if(config.action==='batch') {
        const button=edit.getByRole('button',{name:'建立逐人关联批次',exact:true});
        await expect(button).toBeEnabled();
        const [res]=await Promise.all([
          page.waitForResponse(r=>r.url().endsWith('/onboarding-batch')&&r.request().method()==='POST'),
          button.click(),
        ]);
        expect(res.status(),await res.text()).toBe(200); report.batch=await res.json();
        await expect(page.getByText('相关采购整单聚合。',{exact:false})).toBeVisible();
      } else {
        const proposed=page.waitForResponse(r=>r.url().endsWith('/proposals')&&r.request().method()==='POST');
        const drafted=page.waitForResponse(r=>r.url().endsWith('/turns')&&r.request().method()==='POST');
        await edit.getByRole('button',{name:'核对依据并预演入职方案',exact:true}).click();
        const res=await proposed;
        report.proposal_status=res.status();
        expect(res.status(),await res.text()).toBe(200);
        const input=res.request().postDataJSON();
        report.proposal_input={...input,request:{...input.request,procurement:input.request.procurement ? {
          ...input.request.procurement,lines:input.request.procurement.lines?.map(({quote,...line})=>({...line,has_supplier_quote:!!quote}))
        }:null}};
        report.proposal=await res.json();
        const turn=await drafted;
        report.draft=JSON.parse(turn.request().postDataJSON().facts.onboarding_draft);
        if(config.action==='prepare_model') {
          expect(report.draft.model_source.turn_key).toBe(config.modelTurn);
          expect(input.request.target_person_ids).toEqual(config.modelPeople);
          expect((input.request.procurement?.lines||[]).map(l=>l.item_id).sort()).toEqual([...config.modelItems].sort());
        }
        await expect(page.getByLabel('方案区')).toContainText('原入职预演已完成',{timeout:45000});
        await expect(page.getByRole('button',{name:'确认并提交',exact:true})).toBeEnabled();
        if(config.future) await expect(page.getByLabel('方案区')).toContainText('尚未到生效时间');
      }
      report.hash=new URL(page.url()).hash;
      }
    } else if(config.action==='submit') {
      // r5 (2026-11-11): one explicit click confirms this version and submits it under the confirmation key.
      const confirmButton=page.getByRole('button',{name:'确认并提交',exact:true});
      await expect(confirmButton).toBeEnabled();
      const response=page.waitForResponse(r=>r.url().endsWith('/submissions')&&r.request().method()==='POST');
      const [confResponse]=await Promise.all([
        page.waitForResponse(r=>r.url().endsWith('/confirmations')&&r.request().method()==='POST'),
        confirmButton.click(),
      ]);
      expect(confResponse.status(),await confResponse.text()).toBe(200);
      const res=await response; expect(res.status(),await res.text()).toBe(200); report.submission=(await res.json()).request_ref;
      await expect(page.getByLabel('活动区')).toContainText(report.submission.id);
      await page.reload(); await login();
      await expect(page.getByLabel('活动区')).toContainText(report.submission.id);
      expect(report.requests.filter(r=>r.path.endsWith('/submissions')&&r.method==='POST')).toHaveLength(1);
    } else if(config.action==='result') {
      await expect(page.getByLabel('活动区')).toContainText(config.expected || '原入职申请状态：已完成',{timeout:20000});
      if(config.expectedRecipient) {
        const deliveries=page.getByLabel('活动区').getByLabel('真实采购交付',{exact:true});
        await expect(deliveries).not.toHaveCount(0);
        report.delivery_projection_count=await deliveries.count();
        for(let i=0;i<report.delivery_projection_count;i++) {
          await expect(deliveries.nth(i)).toContainText('使用人 '+config.expectedRecipient);
        }
        const deliveryTexts=(await deliveries.allTextContents()).map(text=>text.replace(/\s+/g,' ').trim());
        expect(new Set(deliveryTexts).size).toBe(1);
        report.delivery_projections_consistent=true;
      }
      await expect(page.getByLabel('入职方案编辑')).toContainText('服务端日期');
    }
    await expect(page.getByLabel('对话区')).toBeVisible();
  }
  await page.screenshot({path:path.join(config.output,'page.png'),fullPage:true});
  await page.setViewportSize({width:config.mobile ? 1440:390,height:1000});
  await page.screenshot({path:path.join(config.output,config.mobile?'desktop.png':'mobile.png'),fullPage:true});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
  expect(report.errors).toEqual([]); report.result='passed';
}catch(e){report.result='failed';report.failure=String(e);await page.screenshot({path:path.join(config.output,'failure.png'),fullPage:true}).catch(()=>{});throw e;}
finally{await writeFile(path.join(config.output,'network-and-result.json'),JSON.stringify(report,(k,v)=>
  ['quote','auto_confirmation','credential'].includes(k)&&typeof v==='string'?'<opaque confirmation omitted>':v,2));await browser.close();}
