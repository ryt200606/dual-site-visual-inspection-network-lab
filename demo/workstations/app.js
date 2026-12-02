"use strict";
const $ = id => document.getElementById(id);
const node = (tag, text) => { const n=document.createElement(tag); if(text!==undefined)n.textContent=text; return n; };
let ctx, state, chosenLot="", selected=null, imageRequest=0;
const roles={branch:"分部复检台",hq:"总部质量台",observer:"网络观测台"};
const labels={hold:"隔离",sample:"加抽",release:"解禁",maintain:"维持隔离",held:"隔离中",open:"可放行",released:"已解禁",
  pending:"待送达",applied:"已执行",awaiting_sample:"已领取，待加抽",sample_ok:"加抽复核通过",sample_ng:"加抽复核未通过",rejected_stale:"已拒绝过期指令",received:"已接收",completed:"已完成",shipment_blocked:"拒绝出库",inspection:"检验入库",review:"人工复核",receipt:"执行回执"};
function alertMessage(text,error=false){$("notice").textContent=text;$("notice").classList.toggle("error",error);}
async function request(path,data){
  const response=await fetch(path,data?{method:"POST",headers:{"Content-Type":"application/json","X-Workstation":"1"},body:JSON.stringify(data)}:{});
  const body=await response.json();
  if(!response.ok)throw Error(body.error||body.detail||body.message||JSON.stringify(body));
  return body;
}
function metric(holder,label,value){const d=node("div");d.className="metric";d.append(node("span",label),node("strong",value));holder.append(d);}
function table(holder,heads,rows){
  holder.replaceChildren();
  if(!rows.length){holder.append(node("small","暂无记录"));return;}
  const t=node("table"),h=t.createTHead().insertRow();for(const title of heads)h.append(node("th",title));
  const b=t.createTBody();for(const values of rows){const row=b.insertRow();for(const value of values){const c=row.insertCell();if(value instanceof Node)c.append(value);else c.textContent=value??"—";}}
  holder.append(t);
}
function button(text,fn){const b=node("button",text);b.type="button";b.className="link";b.onclick=fn;return b;}
function cn(x){return labels[x]||x||"—";}
function fmtTime(t){if(!t)return "—";return new Date(typeof t==="number"?(t<1e12?t*1000:t):t).toLocaleTimeString("zh-CN",{hour12:false});}
async function pick(record){
  const ticket=++imageRequest;selected=record;$("masknote").textContent="";
  $("photo").width=0;$("empty").hidden=false;$("empty").textContent=record?"正在读取原图…":"选取已保存的记录，可在此查看原图与预测区域。";$("imagedetail").textContent="";
  if(!record)return;
  const photo=new Image();photo.onload=()=>{
    if(ticket!==imageRequest)return;
    const c=$("photo");c.width=photo.naturalWidth;c.height=photo.naturalHeight;
    const g=c.getContext("2d");g.drawImage(photo,0,0);
    const box=record.predicted_bbox;
    if(Array.isArray(box)&&box.length===4){g.strokeStyle="#ffbc48";g.lineWidth=Math.max(2,c.width/150);g.strokeRect(box[0],box[1],box[2]-box[0],box[3]-box[1]);}
    if(record.predicted_verdict==="NG" && record.model_version && record.source_sha256){
      const overlay=new Image();overlay.onload=()=>{if(ticket===imageRequest){g.drawImage(overlay,0,0);$("masknote").textContent="橙色区域由工作站对同一原图使用同版本模型复算。";}};
      overlay.onerror=()=>{if(ticket===imageRequest)$("masknote").textContent="仅显示检验时保存的预测边框。";};
      overlay.src="/mask?"+new URLSearchParams({id:record.id,model:record.model_version,sha:record.source_sha256});
    }
    $("empty").hidden=true;
  };photo.onerror=()=>{if(ticket===imageRequest)$("empty").textContent="当前岗位尚未取得原图";};
  photo.src="/v3/image?"+new URLSearchParams({id:record.id});
  $("imagedetail").textContent=[record.id,record.source_id,record.model_version,record.local_saved?"分部已保存":"",record.hq_confirmed?"总部已确认":"总部待确认",record.image_archived?"原图已归档":"原图待归档",record.score!=null?"分数 "+Number(record.score).toFixed(3):"",record.latency_ms!=null?Number(record.latency_ms).toFixed(1)+" ms":""].filter(Boolean).join("　");
}
function showLot(){
 const hasLot=r=>!chosenLot||r.lot===chosenLot;
 const records=(state.inspections||[]).filter(hasLot).slice().reverse();
 if(ctx.role==="observer"){
   table($("records"),["记录","模型判定","原图归档","SHA-256"],records.map(r=>[r.id,r.predicted_verdict,r.image_archived?"已归档":"待归档",r.source_sha256||"—"]));
 }else{
   table($("records"),["记录","模型判定","原始视图"],records.map(r=>[button(r.id,()=>pick(r)),r.predicted_verdict,r.source_id]));
 }
 const same=records.find(r=>r.id===selected?.id);if(ctx.role!=="observer")pick(same||records[0]||null);
 const commands=(state.commands||[]).filter(hasLot).slice().reverse();
 table($("commands"),["工单","动作","状态 / 回执"],commands.map(c=>[c.id,cn(c.action),cn((state.receipts||[]).filter(r=>r.command_id===c.id).at(-1)?.status||c.status||"pending")]));
 const events=(state.events||[]).filter(hasLot).slice().sort((a,b)=>b.at-a.at);
 table($("events"),["时间","事件","关联编号"],events.map(e=>[fmtTime(e.at),cn(e.kind),e.ref||e.id]));
}
async function refreshNetwork(){
  const holder=$("paths");holder.replaceChildren();
  const info=await request("/telemetry");
  if(!info.available){holder.append(node("p","现场路径遥测暂不可用"));return;}
  const telemetry=info.state;
  for(const [key,value] of Object.entries(telemetry.business_paths||{})){
    metric(holder,({metadata:"判定路径",image:"图像路径",query:"查询路径"})[key]||key,value==="none"?"无可用路径":String(value).toUpperCase());
  }
  const measured=telemetry.business_observation||{};
  for(const [key,label,unit] of [["ack_ms","判定确认","ms"],["hq_health_ms","总部本地健康请求","ms"],["oldest_pending_metadata_ms","边缘最早待确认","ms"],["primary_queue_bytes","主线业务队列","B"]]){
    metric(holder,label,measured.fresh&&Number.isFinite(measured[key])?Number(measured[key].toFixed(1))+" "+unit:"暂无新样本");
  }
  metric(holder,"路由采样时间",fmtTime(telemetry.updated_at||info.mtime));
}
async function refresh(){
  if(ctx.role==="observer")await refreshNetwork();
  let payload;let reachable=true;
  try{payload=await request("/v3/state?"+new URLSearchParams({site:ctx.site}));if(ctx.role==="observer")alertMessage("");}
  catch(error){
    if(ctx.role!=="observer")throw error;
    payload={};reachable=false;
    alertMessage("总部业务查询暂不可达；本机路由观测显示在上方。",true);
  }
  state=payload;const lots=state.lots||[];if(!lots.some(l=>l.lot===chosenLot))chosenLot=lots[0]?.lot||"";
  $("lots").replaceChildren(...lots.map(l=>{const opt=node("option",l.lot+"　"+cn(l.status));opt.value=l.lot;return opt;}));$("lots").value=chosenLot;
  $("kpis").replaceChildren();metric($("kpis"),"生产批次",lots.length);metric($("kpis"),"隔离中",lots.filter(l=>l.status==="held").length);metric($("kpis"),"已保存的检验",(state.inspections||[]).length);metric($("kpis"),"执行回执",(state.receipts||[]).length);
  showLot();
  if(!reachable){
    for(const cell of $("kpis").querySelectorAll("strong"))cell.textContent="未知";
    for(const id of ["records","commands","events"])$(id).replaceChildren(node("small","本次未取得总部数据"));
  }
}
function form(title,endpoint,fields){
  const detail=node("details"),summary=node("summary",title);detail.append(summary);
  const frm=node("form");detail.append(frm);const inputs={};
  for(const [key,caption,kind,optional] of fields){
    const l=node("label",caption);let el;
    if(Array.isArray(kind)){el=node("select");for(const [value,name] of kind){const op=node("option",name);op.value=value;el.append(op);}}
    else {el=node("input");el.type=kind||"text";if(el.type==="file")el.accept="image/jpeg";}
    el.name=key;el.required=!optional;inputs[key]=el;l.append(el);frm.append(l);
  }
  detail.ontoggle=()=>{if(!detail.open)return;if(inputs.lot&&!inputs.lot.value)inputs.lot.value=chosenLot;if(inputs.record_id&&!inputs.record_id.value)inputs.record_id.value=selected?.id||"";};
  const submit=node("button","提交");frm.append(submit);
  frm.onsubmit=async e=>{e.preventDefault();submit.disabled=true;let failure=null;
    try{const data={};for(const [key,el] of Object.entries(inputs)){if(el.type==="file"){const f=el.files[0];if(f){data[key]=await new Promise((res,rej)=>{const r=new FileReader();r.onload=()=>res(r.result.split(",")[1]);r.onerror=rej;r.readAsDataURL(f);});}}else if(el.value.trim())data[key]=el.value.trim();}
      if(endpoint==="commands")data.site=ctx.site;
      const reply=await request("/v3/"+endpoint,data);alertMessage("已提交　"+(reply.id||data.id||title));
    }catch(err){failure=err.message;}finally{submit.disabled=false;try{await refresh();}catch(err){failure=failure||err.message;}if(failure)alertMessage(failure,true);}
  };
  $("actions").append(detail);
}
async function start(){
 ctx=await request("/context");document.title=roles[ctx.role]+" · 双基地质检";$("title").textContent=roles[ctx.role];$("station").textContent=ctx.site+" 站";$("source").textContent=ctx.namespace||"本机岗位服务";$("run").textContent=ctx.run_id;$("net").hidden=ctx.role!=="observer";
 if(ctx.role==="observer"){$("imagebox").hidden=true;$("imagebox").previousElementSibling.hidden=true;$("desk").querySelector(".workflow h2").hidden=true;$("desk").className="";}
 if(ctx.role==="branch"){
  form("采集工件影像","inspection",[["id","工件键（站点/相机/批号/序号）"],["lot","生产批次"],["source_id","原始视图编号"],["image_b64","JPEG 原图","file"],["sample_for","关联加抽工单","text",true],["supplier_lot","供应批号","text",true]]);
  form("登记人工复核","reviews",[["id","复核编号"],["record_id","工件键"],["verdict","复核结果",[["NG","确认缺陷并隔离"],["OK","未见缺陷"]]],["note","复核依据"]]);
  form("尝试出库","shipments",[["id","发货单号"],["lot","生产批次"],["destination","去向"]]);
 }
 if(ctx.role==="hq"){
  const siteSelect=node("select");
  siteSelect.setAttribute("aria-label","主管查看的生产基地");
  for(const site of ["B","A"]){const option=node("option",site+" 基地");option.value=site;siteSelect.append(option);}
  $("station").replaceChildren(siteSelect);
  siteSelect.onchange=()=>{ctx.site=siteSelect.value;chosenLot="";selected=null;refresh().catch(e=>alertMessage(e.message,true));};
  form("签发处置单","commands",[["id","工单号"],["lot","生产批次"],["action","动作",[["sample","要求加抽"],["hold","隔离批次"],["release","授权解禁"],["maintain","维持隔离"]]],["note","处置理由"]]);
  form("登记退货","returns",[["id","退货单号"],["shipment_id","原发货单号"],["note","退货原因"]]);
 }
 $("lots").onchange=()=>{chosenLot=$("lots").value;showLot();};
 $("refresh").onclick=()=>refresh().catch(e=>alertMessage(e.message,true));
 $("traceform").onsubmit=async e=>{e.preventDefault();try{const d=await request("/v3/trace?"+new URLSearchParams(ctx.role==="hq"?{id:$("query").value}:{id:$("query").value,site:ctx.site}));
 const rows=[];
 if(d.distribution==="historical_not_registered"){
   rows.push(["历史检验",d.key,d.legacy_metadata?.verdict||"已登记"]);
   rows.push(["原图摘要",d.sha||"未留图",d.image_present?"原档可查":"未留图"]);
   rows.push(["生产批与物流",d.key,"未登记"]);
 }
 for(const [key,title] of [["lots","批次"],["inspections","检验"],["reviews","复核"],["commands","工单"],["receipts","回执"],["shipments","发货"],["returns","退货"]]){
   for(const row of d[key]||[]){
     let identifier=row.id||row.lot;
     if(key==="inspections"&&ctx.role!=="observer"){
       identifier=button(row.id,async()=>{
         try{
           if(ctx.role==="hq"&&row.site!==ctx.site){
             ctx.site=row.site;$("station").querySelector("select").value=row.site;
           }
           chosenLot=row.lot;selected=row;
           await refresh();
           $("imagebox").scrollIntoView({block:"center"});
         }catch(error){alertMessage(error.message,true);}
       });
     }
     rows.push([title,identifier,row.source_id||row.action||row.verdict||row.status||row.destination||row.shipment_id||"—"]);
   }
 }
 table($("trace"),["环节","标识","记录"],rows);}catch(err){alertMessage(err.message,true);}};
 await refresh();
}
start().catch(err=>alertMessage(err.message,true));

