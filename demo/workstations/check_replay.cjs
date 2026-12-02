const fs=require("node:fs"),path=require("node:path"),{pathToFileURL}=require("node:url");
const {chromium}=require("playwright");
const root=path.resolve(__dirname,"../.."), latest=JSON.parse(fs.readFileSync(path.join(root,"demo/evidence/v3/showcase/latest.json")));
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.MVQ_BROWSER?{executablePath:process.env.MVQ_BROWSER}:{})});
 const url=pathToFileURL(path.join(root,"deliverables/质检处置_离线实测回放.html")).href;
 const frames=[];
 try{
 for(const width of [1280,390]){
   const page=await browser.newPage({viewport:{width,height:840}});
   const errors=[];page.on("pageerror",e=>errors.push(e.message));
   await page.route(/^https?:/,route=>{errors.push("unexpected network dependency");return route.abort();});
   await page.goto(url);await page.locator("#capture").evaluate(im=>im.decode());
   for(let i=0;i<latest.stages;i++){
     const status=await page.locator("#facts").innerText();
     if(i===1&&!status.includes("已隔离"))throw Error("offline lot state missing");
     const size=await page.evaluate(()=>({viewport:innerWidth,body:document.documentElement.scrollWidth,width:document.querySelector("img").naturalWidth}));
     if(size.body>size.viewport+1||!size.width)throw Error("page overflow or unreadable capture");
     frames.push({width,stage:i+1,title:await page.locator("#title").innerText()});
     if(i+1<latest.stages)await page.locator("#next").click();
   }
   if(errors.length)throw Error(errors.join("; "));await page.close();
 }
 fs.writeFileSync(path.join(root,"demo/evidence/v3/showcase",latest.run_id,"replay-qa.json"),JSON.stringify({run_id:latest.run_id,offline:true,frames},null,2));console.log("PASS",frames.length);
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
