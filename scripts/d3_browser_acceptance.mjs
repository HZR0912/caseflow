// Real Edge and real business responses. No routing or response replacement.
import { createRequire } from 'node:module';
import { mkdir, writeFile, readFile } from 'node:fs/promises';
import path from 'node:path';
const require = createRequire(path.resolve('apps/web/package.json'));
const {chromium, expect} = require('@playwright/test');
const config = JSON.parse(process.env.CASEFLOW_D3_BROWSER);
await mkdir(config.output, {recursive:true});
const browser = await chromium.launch({headless:true, channel:process.platform==='win32'?'msedge':undefined});
const report = {mode:config.mode, result:'running', requests:[], errors:[]};
let page;
try {
  page = await browser.newPage({viewport:{width:1440,height:1000}});
  page.on('pageerror', e=>report.errors.push(String(e)));
  page.on('response', r=>{
    const u=new URL(r.url());
    if(u.pathname.startsWith('/v1/')) report.requests.push({path:u.pathname,method:r.request().method(),status:r.status()});
  });
  async function login(actor) {
    await page.locator('#credential').fill(actor);
    await page.locator('.login-submit').click();
    await expect(page.locator('.interface-switch button').first()).toBeEnabled();
  }
  const actor=config.mode==='incomplete'?'lead':'emp';
  const expected = ({structured:'未配置模型',test_model:'当前查证未发现可用许可',quote_valid:'已取得供应方报价',quote_mismatch:'商品、数量、使用人或报价依据不一致',incomplete:'人员查询可能不完整'})[config.mode];
  const calls=config.mode==='structured'?0:config.mode==='incomplete'?2:3;
  await page.goto(config.baseUrl+'/approvals'); await login(actor);
  if(config.mode==='incomplete') await page.getByRole('button',{name:'办事助手',exact:true}).click();
  await page.getByLabel('业务类型').locator(`[data-business="${config.mode==='incomplete'?'offboarding':'procurement'}"]`).click();
  await page.getByRole('button',{name:'新建办理会话',exact:true}).click();
  await page.getByLabel('描述需求').fill(config.mode==='incomplete' ? '请查当前范围的人员，先明确离职办理对象，不提交。' : '请查 ci-seat 商品与当前可复用许可，先查证，不提交。');
  await page.getByRole('button',{name:'保存本轮需求',exact:true}).click();
  await expect(page.getByLabel('对话区')).toContainText('会话版本 1');
  await page.getByRole('button',{name:'查证本轮需求',exact:true}).click();
  const result = page.getByLabel('查证结果');
  await expect(result).toContainText(expected, {timeout:60000});
  await expect(result).toContainText(`模型调用 ${calls} 次`, {timeout:15000});
  await expect(page.getByLabel('方案区')).toContainText('尚无当前可确认方案');
  await page.screenshot({path:path.join(config.output,'desktop-result.png'),fullPage:true});
  const url=page.url();
  await writeFile(path.join(config.output,'restart-request.json'), '{}');
  for(let i=0;i<600;i++){
    try{await readFile(path.join(config.output,'restarted.json'));break;}
    catch{await new Promise(r=>setTimeout(r,100));if(i===599)throw Error('restart timed out');}
  }
  await page.reload(); await login(actor);
  await expect(result).toContainText(`模型调用 ${calls} 次`);
  await expect(result).toContainText(expected);
  await page.getByRole('button',{name:'查证本轮需求',exact:true}).click();
  await expect(page.getByRole('button',{name:'重新读取',exact:true})).toBeEnabled();
  await expect(result).toContainText(`模型调用 ${calls} 次`);
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(config.output,'mobile-restored.png'),fullPage:true});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
  if(config.mode==='quote_valid') {
    const beforeRevoke = report.requests.length;
    const reread = page.getByRole('button',{name:'重新读取',exact:true});
    const refreshIfPresent = () => reread.evaluateAll(buttons=>buttons[0]?.click());
    await writeFile(path.join(config.output,'revoke-request.json'), '{}');
    for(let i=0;i<600;i++){
      try{await readFile(path.join(config.output,'revoked.json'));break;}
      catch{await new Promise(r=>setTimeout(r,100));if(i===599)throw Error('revocation timed out');}
    }
    if(config.clearedFirst) {
      // Force the ordering seen when a pending authorized read returns 403 before the check.
      await refreshIfPresent();
      await expect(page.locator('#credential')).toBeVisible();
    }
    await refreshIfPresent();
    await expect(page.locator('#credential')).toBeVisible();
    await expect(page.getByLabel('查证结果')).toHaveCount(0);
    await expect(page.getByLabel('对话区')).toHaveCount(0);
    await expect(page.getByRole('button',{name:'退出',exact:true})).toHaveCount(0);
    expect(report.requests.slice(beforeRevoke).some(r=>r.status===403 && r.path.includes('/assistant/conversations'))).toBe(true);
    await page.screenshot({path:path.join(config.output,'revoked-cleared.png'),fullPage:true});
    report.revocation='403_and_private_result_cleared';
  }
  if(config.mode!=='quote_valid') await page.getByRole('button',{name:'退出',exact:true}).click();
  await page.goto(url); await login('peer');
  // Identity switch intentionally discards the previous object's route; forge it only after login.
  await page.evaluate(hash => { location.hash = hash; }, new URL(url).hash);
  await expect(page.getByRole('alert')).toBeVisible();
  await expect(page.getByLabel('查证结果')).toHaveCount(0);
  expect(report.requests.some(r=>r.status===404 && r.path.includes('/assistant/conversations/'))).toBe(true);
  expect(report.requests.filter(r=>r.method==='POST' && /\/(submissions|proposals|confirmations)$/.test(r.path))).toHaveLength(0);
  expect(report.errors).toEqual([]);
  report.result='passed';
} catch(e) {
  report.result='failed'; report.failure=String(e);
  if(page) await page.screenshot({path:path.join(config.output,'failure.png'),fullPage:true}).catch(()=>{});
  throw e;
} finally {
  await writeFile(path.join(config.output,'network-and-result.json'),JSON.stringify(report,null,2));
  await browser.close();
}
