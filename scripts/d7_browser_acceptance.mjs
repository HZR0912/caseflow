// Real Edge and HTTP responses. No request interception or synthetic success responses.
import { createRequire } from 'node:module';
import { mkdir, writeFile, access } from 'node:fs/promises';
import path from 'node:path';
const require = createRequire(path.resolve('apps/web/package.json'));
const { chromium, expect: baseExpect } = require('@playwright/test');
const expect = baseExpect.configure({timeout:30000});
const cfg = JSON.parse(process.env.CASEFLOW_D7_BROWSER);
await mkdir(cfg.output, { recursive: true });
const channel = process.platform === 'win32' ? 'msedge' : undefined;
let browser;
if (cfg.action === 'zoom') {
  const profile=path.join(cfg.output,'zoom-profile');
  await mkdir(path.join(profile,'Default'),{recursive:true});
  // Chromium's persisted browser page-zoom preference, not CSS zoom or pinch scaling.
  await writeFile(path.join(profile,'Default','Preferences'),JSON.stringify({partition:{default_zoom_level:{x:Math.log(2)/Math.log(1.2)}}}));
  browser=await chromium.launchPersistentContext(profile,{headless:true,channel,viewport:null,args:['--window-size=1440,900']});
} else browser = await chromium.launch({ headless: true, channel });
const report = { phase: cfg.phase, result: 'running', requests: [], pages: [], errors: [] };
async function waitFile(file) { await expect.poll(async()=>{try {await access(file);return true}catch{return false}}, {timeout:60000}).toBe(true); }
async function login(page, actor, route='/workspace/home') {
  await page.goto(cfg.baseUrl + '/approvals#' + route);
  await page.locator('#credential').fill(actor);
  await page.locator('.login-submit').click();
  await expect(page.locator('.interface-switch button').first()).toBeEnabled();
}
async function keyboardDecision(page, buttonName) {
  const attempts=[];
  report.approvalAttempts=attempts;
  for(let attempt=0;attempt<3;attempt++) {
    const button=page.getByRole('button',{name:buttonName,exact:true});
    await expect(button).toBeEnabled();
    await button.focus();await expect(button).toBeFocused();
    const pending=page.waitForResponse(r=>r.url().endsWith('/decision')&&r.request().method()==='POST');
    await page.keyboard.press('Enter');const response=await pending;
    const body=await response.json();
    attempts.push({status:response.status(),body,request:response.request().postDataJSON(),at:Date.now()});
    if(response.status()===200) {
      expect(new Set(attempts.map(a=>a.request.operation_id)).size).toBe(1);
      return body;
    }
    // Exercise the visible explicit user retry contract, retaining the original
    // operation key. Every failed transport result remains in the evidence.
    expect(response.status(),JSON.stringify(body)).toBe(409);
    expect(body.detail).toBe('approval_busy_retry');
    await expect(page.getByRole('alert')).toContainText('该申请正在处理，请稍后重试');
  }
  throw new Error('approval remained busy after three explicit keyboard attempts');
}
async function geometry(page, label) {
  const data = await page.evaluate(()=>({width:innerWidth,scroll:document.documentElement.scrollWidth,
    cards:[...document.querySelectorAll('.detail-layout > .panel,.detail-aside .ui-card')].map(e=>({padding:getComputedStyle(e).padding,font:getComputedStyle(e).fontSize})),
    aside:document.querySelector('.detail-aside')?.getBoundingClientRect().width,
    bodyFont:getComputedStyle(document.querySelector('.app-shell')).fontSize,
    bodyLine:getComputedStyle(document.querySelector('.app-shell')).lineHeight}));
  report.pages.push({label,geometry:data});
  expect(data.scroll, label+' horizontal overflow').toBeLessThanOrEqual(data.width+1);
  for (const card of data.cards) expect(card.padding, label+' shared card padding').toBe(data.width <= 800 ? '16px' : '24px');
}
try {
  if (cfg.action === 'dag') {
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    await login(page,'hr','/workspace/requests/'+cfg.requestId);
    await page.locator('.flow-dag > summary').click();
    const graph=page.locator('.flow-dag .plan-dag');
    await expect(graph.locator('.dag-node')).toHaveCount(cfg.steps.length);
    const equivalent=graph.locator('.dag-equivalent');
    if(await equivalent.getAttribute('open') === null) await equivalent.locator('summary').click();
    for(const step of cfg.steps) {
      const item=equivalent.locator('li').filter({hasText:'（'+step.id+'）'});
      await expect(item).toHaveCount(1);
      await expect(item).toContainText('前置：'+((step.depends_on || []).join('、') || '无'));
    }
    report.graph={steps:cfg.steps,desktopBox:await graph.boundingBox()};
    if(cfg.steps.length===2) expect(report.graph.desktopBox.height).toBeLessThan(650);
    await geometry(page,'dag-desktop');
    await page.screenshot({path:path.join(cfg.output,'dag-desktop.png'),fullPage:true});
    await page.setViewportSize({width:390,height:844});
    await expect(equivalent.locator('li')).toHaveCount(cfg.steps.length);
    await geometry(page,'dag-mobile');
    await page.screenshot({path:path.join(cfg.output,'dag-mobile.png'),fullPage:true});
    const current=await page.request.get(cfg.baseUrl+'/v1/approval-requests/'+cfg.requestId,{headers:{Authorization:'Bearer hr'}});
    expect(current.status()).toBe(200);report.after=await current.json();
    expect(report.after.plan_hash).toBe(cfg.planHash);
  } else if (cfg.action === 'unknown-balance') {
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    page.on('response',r=>{if(new URL(r.url()).pathname.startsWith('/v1/'))report.requests.push({path:new URL(r.url()).pathname,status:r.status()})});
    await login(page,'finance','/workspace/finance');
    const panel=page.locator('.procurement-panel');
    await expect(panel.getByRole('button',{name:'刷新',exact:true})).toBeEnabled();
    await expect(panel).toContainText('余额未知');
    await expect(panel).not.toContainText('已对账');
    await expect(panel).not.toContainText('¥0.00');
    report.content=await panel.innerText();
    await page.screenshot({path:path.join(cfg.output,'unknown-balance.png'),fullPage:true});
  } else if (cfg.action === 'consistency') {
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    await login(page,'emp','/assistant/'+cfg.sessionId);
    const texts=[];
    async function capture(label) {
      const summary=page.getByLabel('统一业务事实');await expect(summary).toHaveCount(1);
      await expect(summary).toContainText('已交付 1 / 1 席');
      for(const f of cfg.business.fields.filter(f=>f.state==='known')) await expect(summary).toContainText(String(f.value));
      texts.push(await summary.innerText());
      await page.screenshot({path:path.join(cfg.output,label+'.png'),fullPage:true});
    }
    await capture('assistant');
    await page.evaluate(id=>location.hash='/workspace/requests/'+id,cfg.requestId);
    await capture('workspace');
    await expect(page.getByRole('link',{name:'回助手',exact:true})).toBeVisible();
    await page.evaluate(()=>location.hash='/workspace/procurement');
    const panel=page.locator('.procurement-panel');
    await panel.getByRole('button').filter({hasText:'设计研发工具'}).click();
    await capture('original-procurement');
    expect(texts[1]).toBe(texts[0]);expect(texts[2]).toBe(texts[0]);report.sameSummary=texts;
  } else if (cfg.action === 'zoom') {
    const page=await browser.newPage();
    await login(page,'lead','/workspace/requests/'+cfg.requestId);
    await expect(page.getByLabel('统一业务事实')).toBeVisible();
    report.zoom=await page.evaluate(()=>({dpr:devicePixelRatio,width:innerWidth,outerWidth,scale:visualViewport.scale,cssZoom:getComputedStyle(document.documentElement).zoom}));
    expect(report.zoom.dpr).toBe(2);
    expect(report.zoom.width).toBeLessThan(800);
    expect(report.zoom.scale).toBe(1);
    expect(report.zoom.cssZoom).toBe('1');
    await geometry(page,'native-browser-page-zoom-200percent');
    await page.screenshot({path:path.join(cfg.output,'native-200percent.png'),fullPage:true});
    const cdp=await page.context().newCDPSession(page);
    async function captureZoom(name) {
      const metrics=await cdp.send('Page.getLayoutMetrics');
      const raw=await cdp.send('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:{x:0,y:0,width:metrics.contentSize.width,height:metrics.contentSize.height,scale:1}});
      await writeFile(path.join(cfg.output,name),Buffer.from(raw.data,'base64'));
      report.zoomCaptureMetrics=metrics;
    }
    await captureZoom('native-200percent-full.png');
    await page.locator('.action-panel textarea').focus();
    await page.keyboard.insertText('D7真实200%缩放主管确认');await page.keyboard.press('Tab');
    await expect(page.getByRole('button',{name:'主管业务确认',exact:true})).toBeFocused();
    report.zoomApproval=await keyboardDecision(page,'主管业务确认');
    await page.screenshot({path:path.join(cfg.output,'native-200percent-approved.png'),fullPage:true});
    await captureZoom('native-200percent-approved-full.png');
  } else if (cfg.action === 'keyboard') {
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    await login(page,'emp','/workspace/procurement');
    const panel=page.locator('.procurement-panel');
    await expect(panel.getByRole('button',{name:'获取可信报价',exact:true})).toBeEnabled();
    await panel.getByLabel('用途',{exact:true}).focus(); await page.keyboard.insertText('D7键盘办理采购');
    const product=panel.getByLabel('商品',{exact:true});
    // Native Windows select Home chooses the first enabled option, skipping the placeholder.
    await product.focus(); await page.keyboard.press('Home');
    await page.keyboard.press('Tab');
    await expect(product).toHaveValue('ci-seat');
    const people=panel.getByLabel('使用人',{exact:true});
    await people.focus(); await page.keyboard.press('Home'); await page.keyboard.press('Space'); await page.keyboard.press('Tab');
    expect(await people.evaluate(e=>[...e.selectedOptions].map(o=>o.value))).toContain('emp');
    await panel.getByRole('button',{name:'获取可信报价',exact:true}).focus(); await page.keyboard.press('Enter');
    const submit=panel.getByRole('button',{name:'确认报价并提交',exact:true});
    await expect(submit).toBeEnabled();
    const pending=page.waitForResponse(r=>new URL(r.url()).pathname==='/v1/procurement/requests'&&r.request().method()==='POST');
    await submit.focus(); await page.keyboard.press('Enter');
    const submitted=await pending; expect(submitted.status()).toBe(200); report.submission=await submitted.json();
    await page.screenshot({path:path.join(cfg.output,'keyboard-form.png'),fullPage:true});
    await page.getByRole('button',{name:'退出',exact:true}).focus();await page.keyboard.press('Enter');
    await page.locator('#credential').focus();await page.keyboard.insertText('lead');await page.keyboard.press('Enter');
    await expect(page.locator('.interface-switch button').first()).toBeEnabled();
    await page.evaluate(id=>location.hash='/workspace/requests/'+id,report.submission.id);
    await expect(page.locator('.action-panel textarea')).toBeVisible();
    await page.locator('.action-panel textarea').focus();await page.keyboard.insertText('D7键盘主管确认');
    await page.keyboard.press('Tab');
    await expect(page.getByRole('button',{name:'主管业务确认',exact:true})).toBeFocused();
    report.approval=await keyboardDecision(page,'主管业务确认');report.keyboardOnlyControls=true;
    await page.screenshot({path:path.join(cfg.output,'keyboard-approved.png'),fullPage:true});
  } else if (cfg.action === 'late') {
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    page.on('response',r=>{if(new URL(r.url()).pathname.startsWith('/v1/'))report.requests.push({path:new URL(r.url()).pathname,status:r.status()})});
    await login(page,'finance');
    await writeFile(cfg.armedFile,'arm one authentic account response');
    await page.evaluate(()=>location.hash='/workspace/finance');
    await waitFile(cfg.capturedFile);
    if(cfg.switchIdentity) {
      await page.getByRole('button',{name:'退出',exact:true}).click();
      await page.locator('#credential').fill('emp');
      await page.locator('.login-submit').click();
      await expect(page.locator('.interface-switch button').first()).toBeEnabled();
    } else {
      await expect(page.locator('#credential')).toBeVisible({timeout:30000});
    }
    await writeFile(cfg.clearedFile,'sensitive view cleared');
    await waitFile(cfg.sentFile);
    await expect(page.getByText('账户与真实分页流水',{exact:true})).toHaveCount(0);
    await expect(page.locator('main')).not.toContainText('100,000.00');
    report.sensitiveStayedCleared=true;
    await page.screenshot({path:path.join(cfg.output,'late-response-cleared.png'),fullPage:true});
  } else {
  for (const actor of cfg.actors || ['emp', 'lead', 'hr', 'finance', 'security', 'plain_finance']) {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await context.newPage();
    page.on('pageerror', e => report.errors.push(String(e)));
    page.on('response', r => {
      const u = new URL(r.url());
      if (u.pathname.startsWith('/v1/')) report.requests.push({ actor, method: r.request().method(), path: u.pathname, query: u.search, status: r.status() });
    });
    await login(page,actor);
    if(cfg.phase !== 'before') {
      const filter=page.locator('.duty-filter select');
      if(await filter.count()) {
        const before=await page.evaluate(()=>document.querySelector('.sidebar-user')?.textContent);
        for(const value of await filter.locator('option').evaluateAll(es=>es.map(e=>e.value))) {
          await filter.selectOption(value);
          await page.screenshot({path:path.join(cfg.output,actor+'-view-'+value+'.png'),fullPage:true});
        }
        expect(await page.evaluate(()=>document.querySelector('.sidebar-user')?.textContent)).toBe(before);
        report.pages.push({actor,viewFilterOnly:true});
      }
      const homeText=await page.locator('main').innerText();
      report.pages.push({actor,homeText});
    }
    await page.screenshot({ path: path.join(cfg.output, actor + '-home-desktop.png'), fullPage: true });
    const requestId=cfg.requestIds?.[actor] || (['emp','lead','finance'].includes(actor) ? cfg.requestId : null);
    if (!requestId) {
      await page.setViewportSize({ width: 390, height: 844 });
      await page.screenshot({ path: path.join(cfg.output, actor + '-home-mobile.png'), fullPage: true });
      await context.close();
      continue;
    }
    await page.evaluate(id => { location.hash = '/workspace/requests/' + id; }, requestId);
    await expect(page.locator('.detail-page')).toBeVisible();
    const text = await page.locator('.detail-page').innerText();
    report.pages.push({ actor, procurementHasOnboardingFields: /入职日期|邮箱域|仓库权限|0 人/.test(text), text });
    if(cfg.phase !== 'before' && ['emp','lead','finance','hr'].includes(actor)) {
      expect(text).not.toMatch(/入职日期|邮箱域|仓库权限|0 人/);
      await expect(page.getByLabel('统一业务事实')).toBeVisible();
      const response=await page.request.get(cfg.baseUrl+'/v1/approval-requests/'+requestId,{headers:{Authorization:'Bearer '+actor}});
      expect(response.status()).toBe(200);
      const body=await response.json();
      for(const f of body.business.fields.filter(f=>f.state==='known')) expect(text).toContain(String(f.value));
      report.pages.push({actor,projection:body.business});
    }
    for (const [width, height] of (cfg.phase === 'before' ? [[1440,900],[390,844]] : [[1920,1080],[1440,900],[1280,800],[768,1024],[390,844]])) {
      await page.setViewportSize({ width, height });
      if(cfg.phase !== 'before') await geometry(page,actor+'-'+width);
      await page.screenshot({ path: path.join(cfg.output, `${actor}-detail-${width}.png`), fullPage: true });
    }
    if(cfg.phase !== 'before') {
      await page.setViewportSize({width:1440,height:900});
      // Chromium browser zoom: Ctrl+plus is not reliable in headless; CSS zoom with
      // a 720 CSS-pixel viewport exercises the equivalent 200% reflow explicitly.
      await page.setViewportSize({width:720,height:450});
      await geometry(page,actor+'-200percent-reflow');
      await page.screenshot({path:path.join(cfg.output,actor+'-200percent.png'),fullPage:true});
      await page.setViewportSize({width:1440,height:900});
      await page.reload();
      await expect(page.locator('#credential')).toBeVisible();
      await page.locator('#credential').fill(actor); await page.locator('.login-submit').click();
      await expect(page.getByLabel('统一业务事实')).toBeVisible();
      if(actor==='finance') {
        await page.evaluate(()=>location.hash='/workspace/finance');
        await expect(page.getByText('账户与真实分页流水',{exact:true})).toBeVisible();
        await expect(page.locator('.procurement-panel')).toContainText('期初入账');
        await geometry(page,'finance-ledger');
        await page.screenshot({path:path.join(cfg.output,'finance-ledger.png'),fullPage:true});
        await page.evaluate(()=>location.hash='/workspace/rules');
        await expect(page.locator('#threshold-yuan')).toBeVisible();
        await expect(page.getByRole('button',{name:'发布新版本',exact:true})).toBeEnabled();
        await page.locator('#threshold-yuan').fill('5000.001');
        await page.getByLabel('修改理由',{exact:true}).fill('D7 exact decimal validation');
        await page.getByRole('button',{name:'发布新版本',exact:true}).click();
        await expect(page.locator('#threshold-yuan')).toBeFocused();
        await expect(page.locator('#threshold-yuan-error')).toBeVisible();
        report.keyboardErrorFocus=true;
        await page.screenshot({path:path.join(cfg.output,'rules-field-error.png'),fullPage:true});
      }
    }
    await context.close();
  }
  }
  if(cfg.phase !== 'before' && !cfg.action) {
    expect(report.requests.filter(r=>['finance','plain_finance'].includes(r.actor)&&r.path==='/v1/onboarding/personnel')).toHaveLength(0);
    expect(report.requests.filter(r=>r.actor==='emp'&&['/v1/procurement/account','/v1/procurement/ledger'].includes(r.path))).toHaveLength(0);
    expect(report.errors).toEqual([]);
  }
  report.result = 'passed';
} catch (e) {
  report.result = 'failed'; report.failure = String(e); throw e;
} finally {
  await writeFile(path.join(cfg.output, 'network-and-result.json'), JSON.stringify(report, null, 2));
  await browser.close();
}
