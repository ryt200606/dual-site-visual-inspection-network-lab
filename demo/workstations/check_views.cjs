/* Browser regression checks for absent HQ data and independent workstation identities.
   Offline mode replays API fixtures only. Live mode runs read-only checks in the course LAN. */
const {chromium} = require("playwright");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const here = __dirname;
const live = process.argv.includes("--live");
const log = {mode: live ? "read-only real LAN" : "isolated browser responses", checks: []};
async function verify(page) {
  if (!live) {
    await page.route("http://ui.test/**", async route => {
      const url = new URL(route.request().url());
      const file = {"/":"index.html","/app.js":"app.js","/style.css":"style.css"}[url.pathname];
      if (file) return route.fulfill({path:path.join(here,file)});
      if (url.pathname === "/context") return route.fulfill({json:{role:"observer",site:"B",namespace:"mvq-qa",run_id:"BrowserOffline"}});
      if (url.pathname === "/telemetry") return route.fulfill({json:{available:true,mtime:1,state:{
        updated_at:1,business_paths:{metadata:"none",image:"none",query:"none"},business_observation:{fresh:false}}}});
      return route.fulfill({status:503,json:{error:"岗位无法联系总部"}});
    });
    await page.goto("http://ui.test/");
    await page.locator("#notice.error").waitFor();
    assert.match(await page.locator("#notice").innerText(), /总部业务查询暂不可达/);
    assert.equal(await page.getByText("无可用路径",{exact:true}).count(),3);
    assert.equal(await page.locator("#kpis strong").allTextContents().then(x=>x.every(v=>v==="未知")&&x.length===4),true);
    assert.match(await page.locator("#records").innerText(),/未取得总部数据/);
    assert.equal(await page.locator("#actions form").count(),0);
    log.checks.push("dual outage paths remain visible", "missing HQ counts explicitly unknown", "read-only role has no write forms");
    return;
  }
  for (const [port,role,site,ns] of [[8871,"branch","B","mvq-operator"],[8872,"hq","B","mvq-supervisor"],[8873,"observer","B","mvq-qa"],[8874,"branch","A","mvq-operator-a"]]) {
    await page.goto("http://127.0.0.1:"+port+"/");
    const context = await page.evaluate(async()=>await (await fetch("/context")).json());
    assert.deepEqual([context.role, context.site, context.namespace],[role,site,ns]);
    await page.locator("#kpis strong").first().waitFor();
    assert.doesNotMatch(await page.locator("#notice").innerText(), /无法联系|暂不可达/);
    if(role==="observer"){
      assert.equal(await page.locator("#actions form").count(),0);
      assert.match(await page.locator("#paths").innerText(), /主线业务队列/);
    }
    if(role==="hq"){
      const choice=page.getByRole("combobox",{name:"主管查看的生产基地"});
      await Promise.all([page.waitForResponse(r=>r.url().includes("/v3/state?site=A")&&r.status()===200),choice.selectOption("A")]);
      await Promise.all([page.waitForResponse(r=>r.url().includes("/v3/state?site=B")&&r.status()===200),choice.selectOption("B")]);
      const history=process.env.MVQ_HISTORY_KEY;
      if(history){
        await page.locator("#query").fill(history);await page.locator("#traceform button").click();
        await page.getByRole("cell",{name:"未登记",exact:true}).waitFor();
        log.checks.push("original legacy record and explicitly unregistered logistics: "+history);
      }
      const returned=process.env.MVQ_RETURN;
      if(returned){
        await page.locator("#query").fill(returned);await page.locator("#traceform button").click();
        const link=page.locator("#trace button").first();await link.waitFor();
        const record=await link.innerText();await link.click();
        await page.waitForFunction(id=>document.querySelector("#imagedetail").innerText.includes(id)&&document.querySelector("#photo").width>0,record);
        log.checks.push("registered return opens source JPEG: "+record);
      }
    }
    log.checks.push(ns+" authenticated UI loads and exposes its assigned role");
  }
}

(async()=>{
  const browser=await chromium.launch({headless:true,...(process.env.MVQ_BROWSER?{executablePath:process.env.MVQ_BROWSER}:{})});
  try {
    const page=await browser.newPage({viewport:{width:1280,height:860},locale:"zh-CN"});
    const errors=[];page.on("pageerror",e=>errors.push(e.message));
    await verify(page);assert.equal(errors.length,0);
    log.passed=true;
    const dir=path.join(here,"../evidence/v3/showcase");
    fs.writeFileSync(path.join(dir,live?"live-workstations.json":"offline-observer-ui.json"),JSON.stringify(log,null,2));
    console.log(JSON.stringify(log));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
