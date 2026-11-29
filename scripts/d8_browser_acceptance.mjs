// Real Edge/HTTP. No route interception or replacement of business responses.
import { createRequire } from 'node:module';
import { mkdir, writeFile, access } from 'node:fs/promises';
import path from 'node:path';
const require = createRequire(path.resolve('apps/web/package.json'));
const { chromium, expect: baseExpect } = require('@playwright/test');
const expect = baseExpect.configure({timeout:30000});
const c = JSON.parse(process.env.CASEFLOW_D8_BROWSER);
await mkdir(c.output,{recursive:true});
const browser = await chromium.launch({headless:true,channel:process.platform==='win32'?'msedge':undefined});
const context = await browser.newContext({viewport:{width:1440,height:1000}});
const page = await context.newPage();
const report={result:'running',requests:[],errors:[],action:c.action};
function observe(p) {
  p.on('pageerror',e=>report.errors.push(String(e)));
  p.on('response',r=>{const u=new URL(r.url());if(u.pathname.startsWith('/v1/'))report.requests.push({path:u.pathname,method:r.request().method(),status:r.status()});});
}
observe(page);
async function login(p) {
  await p.goto(c.baseUrl+'/approvals'+c.hash);
  await p.locator('#credential').fill(c.actor||'emp'); await p.locator('.login-submit').click();
  await p.evaluate(h=>{location.hash=h},c.hash);
}
async function exists(p) {try {await access(p);return true}catch {return false}}
async function waitFile(p) {await expect.poll(()=>exists(p),{timeout:55000}).toBe(true)}
const panel=()=>page.getByLabel('提交后跟进').first();
try {
  await login(page);
  if(c.action==='gone') {
    await expect(page.getByRole('alert').first()).toBeVisible();
    await expect(page.getByLabel('提交后跟进')).toHaveCount(0);
    report.visible=await page.locator('body').innerText();
  } else if(c.action==='cancel') {
    await page.evaluate(id=>{location.hash='/workspace/requests/'+id},c.requestId);
    await page.getByLabel('取消原因',{exact:true}).fill('保留已付与已交付，只停止未完成范围');
    const pending=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/cancellation'));
    await page.getByRole('button',{name:'取消后续办理',exact:true}).click();
    const r=await pending;expect(r.status()).toBe(200);
    report.cancellation=await r.json();
    await expect(page.getByLabel('取消原因',{exact:true})).toHaveCount(0);
  } else if(c.action==='late_scope') {
    await expect(panel()).toContainText(c.expected);
    await writeFile(path.join(c.barrier,'armed'),'armed');
    await waitFile(path.join(c.barrier,'captured.json'));
    await writeFile(path.join(c.barrier,'browser-captured'),'yes');
    // Parent changes the real organization and releases the old authentic response.
    await waitFile(path.join(c.barrier,'scope-changed'));
    await expect(page.getByLabel('提交后跟进')).toHaveCount(0);
    await writeFile(path.join(c.barrier,'cleared'),'yes');
    await waitFile(path.join(c.barrier,'sent.json'));
    await expect(page.getByLabel('提交后跟进')).toHaveCount(0);
    report.visible=await page.locator('body').innerText();
  } else {
    await expect(panel().locator('.followup-status')).toContainText(c.expected);
    if(c.action==='explain') {
      const response=page.waitForResponse(r=>r.url().endsWith('/explanations')&&r.request().method()==='POST');
      await panel().getByRole('button',{name:'解释当前进度',exact:true}).click();
      const r=await response;expect(r.status()).toBe(200);report.explanation=await r.json();
      await expect(panel().getByLabel('跟进解释')).toContainText(report.explanation.message);
      if(c.realModel) expect(report.explanation.mode).toBe('model');
      await page.screenshot({path:path.join(c.output,'explanation-desktop.png'),fullPage:true});
      await page.setViewportSize({width:390,height:844});
      await page.screenshot({path:path.join(c.output,'explanation-mobile.png'),fullPage:true});
      expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
      await page.setViewportSize({width:1440,height:1000});
      if(c.actionLabel) {
        const admission=page.waitForResponse(r=>r.url().includes('/actions/')&&r.request().method()==='POST');
        await panel().getByRole('button',{name:c.actionLabel,exact:true}).click();
        const r=await admission;report.actionAdmission={status:r.status(),body:await r.json()};
        expect(r.status()).toBe(200);await expect(page).toHaveURL(/workspace\/requests\//);
        report.usedOriginalEntry=true;
        await page.evaluate(h=>{location.hash=h},c.hash);
        await expect(panel()).toContainText(c.expected);
      }
    }
    if(c.action==='twotabs') {
      const second=await context.newPage();observe(second);await login(second);
      await expect(second.getByLabel('提交后跟进')).toContainText(c.expected);
      report.duplicateConfirmations=await Promise.all([page,second].map(p=>p.evaluate(async v=>{
        const r=await fetch(v.path+'/confirmations',{method:'POST',headers:{Authorization:'Bearer '+v.actor,'Content-Type':'application/json'},body:JSON.stringify(v.body)});return {status:r.status,body:await r.json()};
      },{path:c.sessionPath,actor:c.actor||'emp',body:c.confirmationBody})));
      expect(report.duplicateConfirmations.map(r=>r.status)).toEqual([200,200]);
      expect(new Set(report.duplicateConfirmations.map(r=>r.body.confirmation_id)).size).toBe(1);
      const before=await page.request.get(c.baseUrl+c.sessionPath,{headers:{Authorization:'Bearer '+(c.actor||'emp')}});
      const session=await before.json();
      const key=crypto.randomUUID();const body={turn_key:key,expected_version:session.version,content:'继续'};
      report.duplicateTurns=await Promise.all([page,second].map(p=>p.evaluate(async ({base,body,actor})=>{
        const r=await fetch(base+'/turns',{method:'POST',headers:{Authorization:'Bearer '+actor,'Content-Type':'application/json'},body:JSON.stringify(body)});return {status:r.status,body:await r.json()};
      },{base:c.sessionPath,body,actor:c.actor||'emp'})));
      expect(report.duplicateTurns.map(r=>r.status)).toEqual([200,200]);
      expect(new Set(report.duplicateTurns.map(r=>r.body.version)).size).toBe(1);
      // Same original confirmation and business key, sent independently from both tabs.
      report.duplicateSubmissions=await Promise.all([page,second].map(p=>p.evaluate(async v=>{
        const r=await fetch(v.path+'/submissions',{method:'POST',headers:{Authorization:'Bearer '+v.actor,'Content-Type':'application/json','Idempotency-Key':v.key},body:JSON.stringify({confirmation_id:v.confirmation})});return {status:r.status,body:await r.json()};
      },{path:c.sessionPath,actor:c.actor||'emp',key:c.businessKey,confirmation:c.confirmationId})));
      expect(report.duplicateSubmissions.map(r=>r.status)).toEqual([200,200]);
      expect(new Set(report.duplicateSubmissions.map(r=>r.body.request_ref.id)).size).toBe(1);
      await second.close();
    }
    report.events=await panel().locator('[data-event-id]').evaluateAll(es=>es.map(e=>e.getAttribute('data-event-id')));
    expect(new Set(report.events).size).toBe(report.events.length);
  }
  await page.screenshot({path:path.join(c.output,'desktop.png'),fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(c.output,'mobile.png'),fullPage:true});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  expect(report.errors).toEqual([]);
  report.result='passed';
} catch(e) {report.result='failed';report.failure=String(e);await page.screenshot({path:path.join(c.output,'failure.png'),fullPage:true}).catch(()=>{});throw e}
finally {await writeFile(path.join(c.output,'network-and-result.json'),JSON.stringify(report,null,2));await browser.close()}
