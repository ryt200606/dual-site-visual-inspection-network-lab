/* Record one continuously running browser while its user operates both stations. */
const {chromium}=require("playwright");
const fs=require("node:fs"), path=require("node:path"), crypto=require("node:crypto");
const {execFileSync}=require("node:child_process");
const demo=path.resolve(__dirname,"..");
const [runId,mode="network"]=process.argv.slice(2);
if(!/^[A-Za-z0-9]{1,20}$/.test(runId)||!["network","process"].includes(mode))throw Error("record.cjs RUN_ID network|process");
const out=path.join(demo,"evidence","v3","showcase",runId);
fs.mkdirSync(path.dirname(out),{recursive:true});fs.mkdirSync(out);
const lot=runId+"-LOT",supplier=runId+"-SUP",rec="B/CAM01/"+lot+"/1",added="B/CAM02/"+lot+"/2";
const sample=runId+"-EXTRA",release=runId+"-RELEASE",ship=runId+"-SHIP",ret=runId+"-RETURN";
const evidence=JSON.parse(fs.readFileSync(path.join(demo,"evidence/v3/vision/oof.json"),"utf8")).items;
const crack=evidence.find(x=>x.source_id==="kos37/Part0"), clear=evidence.find(x=>x.source_id==="kos03/Part0"&&x.outcome==="TN")||evidence.find(x=>x.outcome==="TN"&&!x.source_id.startsWith("kos37/"));
const jpg=x=>path.join(demo,"data/kolektorsdd",x.source_id+".jpg");
const delay=ms=>new Promise(r=>setTimeout(r,ms));
const basePort=Number(process.env.MVQ_PORT_BASE||(mode==="process"?8971:8871));
const ids=Object.fromEntries(["branch","hq","observer"].map((name,i)=>[name,"http://127.0.0.1:"+(basePort+i)]));
let current="branch",p,browser,context,video;
const book={run_id:runId,mode,lot,supplier,started:new Date().toISOString(),selection:"A known out-of-fold TP and a distinct TN illustrate the workflow; see all 399 blind predictions for performance.",actions:[],frames:[],checks:{}};
function persist(){fs.writeFileSync(path.join(out,"session.json"),JSON.stringify(book,null,2));}
function wsl(args){return execFileSync("wsl.exe",["-d","Ubuntu-24.04","-u","root","--exec",...args],{cwd:demo,timeout:30000,encoding:"utf8",windowsHide:true});}
function link(which,state){
 if(mode==="network")wsl(["bash","network.sh","wan",which,state]);
 book.actions.push({at:Date.now(),action:mode==="network"?"wan":"process_rehearsal",which,state});persist();
}
async function go(where){current=where;await p.goto(ids[where],{waitUntil:"domcontentloaded"});await p.locator("#kpis .metric").first().waitFor({timeout:12000});}
async function api(where,endpoint){const r=await fetch(ids[where]+endpoint);if(!r.ok)throw Error(where+" "+endpoint+" "+r.status);return r.json();}
async function get(where){return api(where,"/v3/state?site=B");}
async function sync(){if(mode==="process"){
 const py=process.env.MVQ_PYTHON||"python",dir=process.env.MVQ_REHEARSAL;
 if(!dir)throw Error("MVQ_REHEARSAL required");
 execFileSync(py,[path.join(demo,"operations/service.py"),"sync","--edge-db",path.join(dir,"B.sqlite"),"--site","B","--keys",path.join(dir,"keys.json"),"--hq-url","http://127.0.0.1:9891"],{timeout:30000,windowsHide:true});
}}
async function until(where,pred){
 const end=Date.now()+55000;
 while(Date.now()<end){await sync();const s=await get(where);if(pred(s))return s;await delay(500);}
 throw Error("Timed out waiting for persisted state at "+where);
}
async function form(name,values,status=200){
 const d=p.locator("details").filter({has:p.locator("summary",{hasText:name})});
 if(!(await d.getAttribute("open")!==null))await d.locator("summary").click();
 for(const [key,value] of Object.entries(values)){
   const el=d.locator('[name="'+key+'"]');
   const tag=await el.evaluate(x=>x.tagName);
   if(key==="image_b64")await el.setInputFiles(value);else if(tag==="SELECT")await el.selectOption(value);else await el.fill(value);
 }
 const resp=p.waitForResponse(r=>r.request().method()==="POST"&&r.url().startsWith(ids[current]+"/v3/"));
 await d.locator("button").click();const result=await resp, data=await result.json();
 if(result.status()!==status)throw Error(name+" returned "+result.status()+": "+JSON.stringify(data));
 book.actions.push({at:Date.now(),station:current,action:name,id:values.id,status:result.status(),response:data});persist();
 await p.waitForFunction(()=>!document.querySelector("button:disabled"));
 await d.locator("summary").click();await delay(450);return data;
}
async function frame(title, explanation){
 await p.getByRole("button",{name:"刷新数据"}).click();
 await delay(350);
 const options=await p.locator("#lots option").evaluateAll(els=>els.map(x=>x.value));if(options.includes(lot))await p.selectOption("#lots",lot);
 await p.evaluate(()=>window.scrollTo(0,0));await delay(600);
 const filename="stage-"+String(book.frames.length+1).padStart(2,"0")+".png";
 await p.screenshot({path:path.join(out,filename)});
 const s=await get(current);
 const state=Object.fromEntries(["lots","inspections","commands","reviews","receipts","shipments","returns","events"].map(k=>[k,(s[k]||[]).filter(r=>r.lot===lot)]));
 const telemetry=mode==="network"?await api(current,"/telemetry"):null;
 book.frames.push({at:Date.now(),station:current,title,explanation,image:filename,state,telemetry});persist(); await delay(900);
}
(async()=>{
 try{
 await goPreflight();
 browser=await chromium.launch({headless:true,...(process.env.MVQ_BROWSER?{executablePath:process.env.MVQ_BROWSER}:{})});
 context=await browser.newContext({viewport:{width:1280,height:860},recordVideo:{dir:out,size:{width:1280,height:860}},locale:"zh-CN"});
 p=await context.newPage();video=p.video();await go("branch");
 await frame("分部开始当班检验","同一浏览器连续操作分部和总部工作站。此批次尚无记录。");
 link("a","down");link("b","down");
 if(mode==="network"){
   const deadline=Date.now()+20000;let confirmed=false;
   while(Date.now()<deadline){const t=await api("branch","/telemetry");if(t.available&&t.state.business_paths?.metadata==="none"){confirmed=true;break;}await delay(350);}
   if(!confirmed)throw Error("dual WAN outage not confirmed by observed FIB");
 }
 const x=await form("采集工件影像",{id:rec,lot,source_id:crack.source_id,image_b64:jpg(crack),supplier_lot:supplier});
 if(x.predicted_verdict!=="NG"||x.source_sha256!==crack.source_sha256)throw Error("live model or image differs");
 await form("登记人工复核",{id:runId+"-REVIEW",record_id:rec,verdict:"NG",note:"现场复核见表面裂纹，登记本地隔离"});
 const local=(await get("branch")).inspections.find(r=>r.id===rec);
 const remote=(await get("hq")).inspections.find(r=>r.id===rec);
 if(!local?.local_saved||local.hq_confirmed||remote)throw Error("offline separation not observed");
 await frame("断网期间分部确认裂纹","边缘 CPU 已读取原 JPEG。人工复核和批次隔离已写入分部，总部尚未取得这条记录。");
 await form("尝试出库",{id:runId+"-BLOCKED",lot,destination:"模拟出库口"},409);
 const blocked=(await get("branch")).events.some(e=>e.kind==="shipment_blocked"&&e.lot===lot);
 if(!blocked)throw Error("denial was not audited");
 await frame("隔离批次出库被拒绝","岗位提交真实出库请求，服务返回 HTTP 409，拒绝事件已持久化。");
 link("b","up");await until("hq",s=>s.inspections.some(r=>r.id===rec&&r.image_archived));
 await go("hq");await frame("恢复后总部按键调回原图","总部的记录与分部的工件键和原图摘要一致。");
 await form("签发处置单",{id:sample,lot,action:"sample",note:"对同批另一独立工件视图加抽一次"});
 await until("branch",s=>s.receipts.some(r=>r.command_id===sample&&r.status==="awaiting_sample"));
 await frame("总部签发加抽单","加抽单带站点、批次、版本及指令号，分部主动拉取。");
 await go("branch");
 const y=await form("采集工件影像",{id:added,lot,source_id:clear.source_id,image_b64:jpg(clear),sample_for:sample,supplier_lot:supplier});
 if(y.source_sha256===x.source_sha256||y.predicted_verdict!=="OK")throw Error("independent sample invalid");
 await form("登记人工复核",{id:runId+"-SAMPLEOK",record_id:added,verdict:"OK",note:"独立加抽样本复核通过"});
 await until("hq",s=>s.receipts.some(r=>r.command_id===sample&&r.status==="sample_ok")&&s.inspections.some(r=>r.id===added&&r.image_archived));
 await frame("分部提交独立样本","第二幅 JPEG 使用对应折外模型运行。加抽工单、样本和复核结果进入同一时间线。");
 await go("hq");await form("签发处置单",{id:release,lot,action:"release",note:"已核实独立加抽图像和回执，授权放行"});
 await until("branch",s=>s.receipts.some(r=>r.command_id===release&&r.status==="applied"));
 await go("branch");await form("尝试出库",{id:ship,lot,destination:"实验客户 A"},201);
 await until("hq",s=>s.shipments.some(r=>r.id===ship));
 await go("hq");await form("登记退货",{id:ret,shipment_id:ship,note:"客户退货教学反查"});
 await p.locator("#query").fill(ret);await p.locator("#traceform button").click();
 await p.locator("#trace tr").nth(1).waitFor();const trace=await api("hq","/v3/trace?id="+encodeURIComponent(ret));
 if(!trace.inspections.some(r=>r.id===rec)||!trace.shipments.some(r=>r.id===ship)||!trace.returns.some(r=>r.id===ret))throw Error("return trace incomplete");
 await frame("结案后从退货单反查","已登记的退货单可定位发货单、生产批、加抽回执和两幅原图。");
 await p.locator("#trace").scrollIntoViewIfNeeded();await delay(1800);
 book.checks={live_cpu:true,offline_local_only:true,shipment_blocked:true,independent_sample:true,release_receipt:true,return_trace:true};
 book.completed=new Date().toISOString();
 }finally{
  try{link("a","up");}finally{link("b","up");}
  if(context)await context.close();if(video){const old=await video.path();fs.renameSync(old,path.join(out,"continuous.webm"));}
  if(browser)await browser.close();persist();
 }
})().catch(e=>{book.error=e.message;persist();console.error(e);process.exitCode=1;});
async function goPreflight(){
 if(mode==="network"&&process.platform!=="win32")throw Error("network recorder requires Windows with WSL");
 if((await get("branch")).lots.some(r=>r.lot===lot))throw Error("run ID already used");
 if(!crack||crack.outcome!=="TP"||!clear)throw Error("demonstration examples do not match the frozen OOF run");
 for(const item of [crack,clear])if(crypto.createHash("sha256").update(fs.readFileSync(jpg(item))).digest("hex")!==item.source_sha256)throw Error("input hash mismatch");
}
