// Genuine HTTP responses; a server-side barrier delays original bytes for loading QA.
import {createRequire} from 'node:module';
import {mkdir,writeFile,access} from 'node:fs/promises';
import path from 'node:path';
const require=createRequire(path.resolve('apps/web/package.json'));
const {chromium,expect}=require('@playwright/test');
const c=JSON.parse(process.env.CASEFLOW_D9_VISUAL);
await mkdir(c.output,{recursive:true});
const browser=await chromium.launch({headless:true,channel:process.platform==='win32'?'msedge':undefined});
const page=await browser.newPage({viewport:{width:1440,height:900}});
const report={result:'running',requests:[],screens:[],errors:[],barrier:'delayed original identity response, unchanged bytes'};
page.on('pageerror',e=>report.errors.push(String(e)));
page.on('response',r=>{const p=new URL(r.url()).pathname;if(p.startsWith('/v1/'))report.requests.push({path:p,status:r.status()})});
const sizes=[[1920,1080],[1440,900],[1280,800],[768,1024],[390,844]];
async function capture(state) {
  for(const [width,height] of sizes) {
    await page.setViewportSize({width,height});
    const geometry=await page.evaluate(()=>({width:innerWidth,scroll:document.documentElement.scrollWidth}));
    expect(geometry.scroll).toBeLessThanOrEqual(width+1);
    if(state==='empty') {
      const lines=await page.locator('.filter-field > span').evaluate(el=>{
        const range=document.createRange();range.selectNodeContents(el);
        return range.getClientRects().length;
      });
      expect(lines,'status filter label must stay on one line').toBe(1);
      geometry.filterLabelLines=lines;
    }
    const file=state+'-'+width+'.png';
    await page.screenshot({path:path.join(c.output,file),fullPage:true});
    report.screens.push({state,width,height,file,geometry});
  }
}
try {
  await page.goto(c.baseUrl+'/approvals#/workspace/requests');
  await writeFile(path.join(c.barrier,'armed'),'hold authentic identity response');
  await page.locator('#credential').fill('emp');await page.locator('.login-submit').click();
  await expect.poll(async()=>{try{await access(path.join(c.barrier,'captured.json'));return true}catch{return false}},{timeout:30000}).toBe(true);
  await expect(page.locator('.login-submit')).toHaveText('正在登录…');
  await expect(page.locator('.login-submit')).toBeDisabled();
  await capture('loading');
  await writeFile(path.join(c.barrier,'release'),'send original response');
  await expect(page.locator('.interface-switch button').first()).toBeEnabled();
  await expect(page.getByText('还没有申请，从第一件事开始',{exact:true})).toBeVisible();
  await capture('empty');
  await page.evaluate(()=>location.hash='/workspace/finance');
  await expect(page.getByRole('heading',{name:'当前入口不在你的授权范围内'})).toBeVisible();
  const denied=await page.request.get(c.baseUrl+'/v1/procurement/account',{headers:{Authorization:'Bearer emp'}});
  expect(denied.status()).toBe(403);report.directDenied={status:403,body:await denied.json()};
  await capture('no-permission');
  await page.evaluate(()=>location.hash='/workspace/requests/00000000-0000-0000-0000-000000000000');
  await expect(page.getByRole('alert')).toBeVisible();
  await expect(page.getByRole('heading',{name:'无法打开申请详情'})).toBeVisible();
  await capture('error');
  expect(report.errors).toEqual([]);report.result='passed';
} catch(e) {report.failure=String(e);report.result='failed';throw e;}
finally {await writeFile(path.join(c.output,'network-and-result.json'),JSON.stringify(report,null,2));await browser.close();}
