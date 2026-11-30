const TOKEN = new URLSearchParams(location.search).get("token");
if (new URLSearchParams(location.search).get("embed")) document.body.classList.add("embed");
document.getElementById("navSettings").href = "/settings?token=" + encodeURIComponent(TOKEN);
const ORDER = ["RUNNING","ASSIGNED","TESTING","REVIEWING","REWORK","MERGE_QUEUED","READY","PENDING","BLOCKED","FAILED","MERGED","COMPLETED","CANCELLED"];
const CN = AIDT.words.status;
function el(tag, attrs={}, ...kids){ const e=document.createElement(tag);
  for (const [k,v] of Object.entries(attrs)) { if(k==="class") e.className=v; else if(v!=null) e.setAttribute(k,v); }
  for (const k of kids.flat()) e.append(k?.nodeType ? k : document.createTextNode(k ?? "")); return e; }
function ago(ts){ if(!ts) return ""; const d=new Date(ts.replace(" ","T")+"Z"); const s=(Date.now()-d)/1000;
  if(s<60) return `${Math.max(0,s|0)} 秒前`;
  if(s<3600) return `${s/60|0} 分钟前`;
  if(s<86400) return `${s/3600|0} 小时前`;
  const mm=String(d.getMonth()+1).padStart(2,"0"), dd=String(d.getDate()).padStart(2,"0");
  return d.getFullYear()===new Date().getFullYear()?`${mm}/${dd}`:`${d.getFullYear()}/${mm}/${dd}`; }
function longText(cls, short, full){
  return full.length <= 120 ? el("div",{class:cls},short)
    : el("details",{}, el("summary",{class:cls},short+" …（展开）"),
        el("div",{class:cls},full));
}
let projectsLoaded=false;
async function load(){
  const p=document.getElementById("project").value;
  const picked=new URLSearchParams(location.search).get("run")||"";
  const qs=new URLSearchParams(); if(p) qs.set("project",p); if(picked) qs.set("run",picked);
  const r=await fetch("/api/dashboard?"+qs,{headers:{"X-Token":TOKEN}});
  if(!r.ok){ document.body.innerHTML="<p style='padding:24px'>无法加载，请用命令行打印的完整链接打开。</p>"; return; }
  const d=await r.json();
  if(!projectsLoaded){ const sel=document.getElementById("project");
    d.projects.forEach(x=>sel.append(el("option",{value:x.id},x.name||x.id))); projectsLoaded=true; }
  const counts=d.counts||{};
  const c=document.getElementById("counts"); c.innerHTML="";
  const total=(d.tasks||[]).length;
  const picks=[["全部任务",total,""],["就绪",counts.READY||0,"READY"],
               ["等待依赖",counts.PENDING||0,"PENDING"],["阻塞",counts.BLOCKED||0,"BLOCKED"],
               ["完成",counts.COMPLETED||0,"COMPLETED"]];
  for(const pair of picks) c.append(el("div",{class:"chip"},el("b",{},String(pair[1])),
    pair[2]?el("span",{class:"st "+pair[2]},pair[0]):pair[0]));
  if(d.note) c.append(el("div",{class:"chip mute"},d.note));
  renderRuns(d);
  const tb=document.getElementById("tasks"); tb.innerHTML="";
  const cv=document.getElementById("cardView"); cv.innerHTML="";
  const tasks=[...(d.tasks||[])].sort((a,b)=>ORDER.indexOf(a.status)-ORDER.indexOf(b.status));
  document.getElementById("runHint").textContent=d.run?"":"（本次启动还没有运行）";
  if(!tasks.length) tb.append(el("tr",{},el("td",{colspan:7,class:"mute"},
    d.run?"这次运行还没有产生任务，等待调度器领取。":"本次启动还没有运行。点「项目与运行」开始一次规划或开发，计数会从 0 开始。")));
  for(const t of tasks){
    const notes=t.rework_notes||[]; const lastNote=notes.length?notes[notes.length-1]:"";
    const rv=(t.last_review||"").trim();
    const rvCls=!rv?(t.retry_count?"review-warn":"mute")
      :rv.startsWith("PASS")?"review-pass"
      :(rv.startsWith("REWORK")||rv.startsWith("BLOCKED"))?"review-rework":"review-warn";
    const rvText=rv|| (t.retry_count?"无审核记录（看返工原因）":"未审核");
    const row=el("tr",{class:"click"+(t.id===taskFilter?" sel":""),title:"点击只看这个任务的模型调用"},
      el("td",{},el("span",{class:"st "+t.status},CN[t.status]||t.status)),
      el("td",{},el("div",{class:"mono"},t.id),el("div",{},t.title),
         t.branch_name?el("div",{class:"mono mute"},t.branch_name):"",
         lastNote?longText("rework","最近返工："+lastNote,notes.join("\n")):"",
         t.last_error?longText("err",t.last_error.slice(0,80),t.last_error):""),
      el("td",{class:"mono"},t.depends_on||""),
      el("td",{},el("div",{},t.assigned_worker||""),
        (()=>{ const m=t.active_model||t.assigned_model; if(!m) return "";
          const who=t.active_model&&t.active_role&&t.active_role!==t.assigned_worker
            ?(ROLE[t.active_role]||t.active_role)+" · ":"";
          const line=el("div",{class:"mono mute taskmodel",title:m},who+modelLabel(m));
          if(t.active_model) line.prepend(el("span",{class:"taskdot"}));
          return line; })()),
      el("td",{title:notes.join("\n")},t.retry_count+"/"+t.max_retries),
      el("td",{},el("span",{class:rvCls},rvText)),
      el("td",{class:"mute"},ago(t.updated_at)));
    const openTask=()=>{ taskFilter = taskFilter===t.id ? "" : t.id; load(); };
    row.tabIndex=0; row.setAttribute("role","button");
    row.setAttribute("aria-label", `${CN[t.status]||t.status}：${t.title||t.id}，点击只看这个任务的模型调用`);
    row.onclick=openTask;
    row.onkeydown=e=>{ if(e.key==="Enter"||e.key===" "){ e.preventDefault(); openTask(); } };
    tb.append(row);
    const card=el("article",{class:"taskcard",tabindex:"0",role:"button",
        "aria-label":`${CN[t.status]||t.status}：${t.title||t.id}`},
      el("div",{class:"meta"},el("span",{class:"st "+t.status},CN[t.status]||t.status),
        t.active_model?el("span",{"class":"modelchip"},
          (ROLE[t.active_role]||t.active_role||"")+" · "+modelLabel(t.active_model)):""),
      el("h3",{},t.title||t.id),
      el("div",{class:"mono meta"},t.id+(t.assigned_worker?" · "+t.assigned_worker:"")),
      lastNote?el("details",{},el("summary",{},"最近返工"),el("div",{class:"rework"},lastNote)):"",
      t.last_error?el("details",{},el("summary",{},"最近错误"),el("div",{class:"err"},t.last_error)):"",
      el("div",{class:"meta"},`依赖 ${t.depends_on||"—"} · 返工 ${t.retry_count}/${t.max_retries} · ${ago(t.updated_at)}`));
    card.onclick=openTask;
    card.onkeydown=e=>{ if(e.key==="Enter"||e.key===" "){ e.preventDefault(); openTask(); } };
    cv.append(card);
  }
  const ev=document.getElementById("events"); ev.innerHTML="";
  for(const e of d.events){ let pl=""; try{ const o=JSON.parse(e.payload_json||"{}");
      pl=Object.entries(o).map(pair=>pair[0]+"="+(typeof pair[1]==="object"?JSON.stringify(pair[1]):pair[1])).join(" "); }catch(err){}
    ev.append(el("tr",{},el("td",{class:"mute",style:"white-space:nowrap"},ago(e.created_at)),
      el("td",{},el("b",{},e.event_type)," ",el("span",{class:"mono"},e.task_id||""),el("div",{class:"mute mono"},pl.slice(0,200))))); }
  const us=document.getElementById("usage"); us.innerHTML="";
  for(const u of d.usage) us.append(el("tr",{},el("td",{class:"mono"},u.model_id+(u.status!=="OK"?" ("+u.status+")":"")),
    el("td",{},String(u.calls)),el("td",{},String(u.input_tokens||0)),el("td",{},String(u.output_tokens||0))));
  if(!d.usage.length) us.append(el("tr",{},el("td",{colspan:4,class:"mute"},"暂无调用")));
  await loadCalls(p,d.window,d.run&&d.run.persisted?d.run.id:null);
  document.getElementById("stamp").textContent="每 5 秒刷新 · "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
}
const RUNST={running:"进行中",succeeded:"完成",failed:"失败",stopped:"已停止"};
function runTime(ts){ return ts?new Date(ts*1000).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}):"—"; }
function modelLabel(m){ const s=(m||"").replace(/^openrouter\//,""); return s.split("/").pop()||s; }
function renderLive(d, box){
  const calls=d.active||[]; if(!calls.length) return;
  const seen=new Set(), row=el("div",{class:"livebar"},el("span",{class:"mute"},"当前运行模型"));
  for(const a of calls){
    const key=(a.role||"")+":"+(a.model||""); if(seen.has(key)) continue; seen.add(key);
    const who=ROLE[a.role]||a.role||"模型";
    row.append(el("span",{class:"modelchip",title:(a.role||"")+" · "+(a.model||"")},
      who+" · "+modelLabel(a.model)));
    if(seen.size>=6) break;
  }
  box.append(row);
}
function runStatusClass(s){ return s==="running"?"RUNNING":s==="succeeded"?"COMPLETED":"BLOCKED"; }
function selectRun(id){ const u=new URL(location.href); u.searchParams.set("run",id); location.href=u.toString(); }
function renderRuns(d){
  const box=document.getElementById("runbar"); const wasOpen=document.querySelector(".history")?.open;
  box.innerHTML=""; const runs=d.runs||[];
  if(!d.run){ box.append(el("div",{class:"run empty"},"本次启动还没有运行 · 所有计数从 0 开始")); return; }
  const r=d.run; const live=["ASSIGNED","RUNNING","TESTING","REVIEWING","REWORK","MERGE_QUEUED"];
  const running=(d.tasks||[]).filter(t=>live.includes(t.status)).length;
  const failed=(d.tasks||[]).filter(t=>t.status==="FAILED").length;
  box.append(el("div",{class:"run"},
    el("span",{class:"dot "+(r.status||"")}),
    el("div",{},el("b",{},r.id===runs[0].id?"最近一次运行":"历史运行"),
      el("span",{class:"when"}," · "+(r.label||r.kind)+" · "+runTime(r.started))),
    el("span",{class:"st "+runStatusClass(r.status)},RUNST[r.status]||r.status||""),
    running?el("span",{class:"mute"},"进行中 "+running):"",
    failed?el("span",{class:"mute"},"失败 "+failed):""));
  if(runs.length>1){
    const det=el("details",{class:"history"},el("summary",{},"运行记录（"+runs.length+" 次，点击切换）"));
    det.open=!!wasOpen || r.id!==runs[0].id;
    const list=el("div",{class:"runlist"});
    for(const x of runs){
      const row=el("div",{class:"runrow"+(x.id===r.id?" on":""),title:"查看这次运行"},
        el("span",{class:"dot "+(x.status||"")}), el("span",{class:"mono mute"},runTime(x.started)),
        el("span",{},x.label||x.kind||""), el("span",{class:"mute"},RUNST[x.status]||x.status||""));
      row.onclick=()=>selectRun(x.id); list.append(row);
    }
    det.append(list); box.append(det);
  }
  renderLive(d, box);
}
let taskFilter="";
const ROLE={manager:AIDT.label("role","manager"),architect:AIDT.label("role","architect"),
  reviewer:AIDT.label("role","reviewer")};
const KIND={llm:"",opencode:"OpenCode"};
const CALLST=AIDT.words.call;
function secs(ms){ return ms==null?"":ms<1000?`${ms} ms`:`${(ms/1000).toFixed(1)} 秒`; }
async function loadCalls(p,win,runId){
  const qs=new URLSearchParams(); if(p) qs.set("project",p); if(taskFilter) qs.set("task",taskFilter);
  if(win){ qs.set("since",win.since); qs.set("until",win.until); }
  if(runId) qs.set("run",runId);
  const r=await fetch("/api/calls?"+qs,{headers:{"X-Token":TOKEN}}); if(!r.ok) return;
  const {calls}=await r.json(); const tb=document.getElementById("calls"); tb.innerHTML="";
  const f=document.getElementById("callFilter"); f.innerHTML="";
  if(taskFilter){ const b=el("button",{class:"btn"},"显示全部"); b.onclick=()=>{taskFilter=""; load();};
    f.append(`只看任务 ${taskFilter} `, b); }
  if(!calls.length) tb.append(el("tr",{},el("td",{colspan:8,class:"mute"},"暂无记录。规划、开发、审核、验收时每次调用模型都会记在这里。")));
  for(const c of calls){
    const row=el("tr",{class:"click",title:"点击查看完整输入和输出"},
      el("td",{class:"mute",style:"white-space:nowrap"},ago(c.created_at)),
      el("td",{},(ROLE[c.role]||c.role)+(KIND[c.kind]?` · ${KIND[c.kind]}`:"")),
      el("td",{class:"mono mute"},c.model||""),
      el("td",{class:"mono"},c.task_id||"（规划/验收）"),
      el("td",{},el("span",{class:"st "+c.status},CALLST[c.status]||c.status)),
      el("td",{},c.kind==="llm"?`${c.input_tokens} / ${c.output_tokens}`:""),
      el("td",{class:"mute"},c.status==="RUNNING"?`${c.elapsed_s??0} 秒…`:secs(c.duration_ms)),
      el("td",{class:"mono mute"},(c.output_preview||"").replace(/\s+/g," ").slice(0,80)));
    row.onclick=()=>openCall(c.id); tb.append(row);
  }
}
let openText={in:"",out:""};
let lastFocus=null;
function closeCallModal(){
  document.getElementById("callBox").classList.remove("on");
  if(lastFocus && lastFocus.focus) lastFocus.focus();
}
async function openCall(id){
  const r=await fetch("/api/calls/"+id,{headers:{"X-Token":TOKEN}}); if(!r.ok) return;
  const c=await r.json(); openText={in:c.input_text,out:c.output_text};
  document.getElementById("callTitle").textContent=`${ROLE[c.role]||c.role} · ${c.model||""} · ${CALLST[c.status]||c.status}${c.task_id?" · "+c.task_id:""}`;
  document.getElementById("callIn").textContent=c.input_text||"（空）";
  document.getElementById("callOut").textContent=c.output_text||"（空）";
  lastFocus=document.activeElement;
  document.getElementById("callBox").classList.add("on");
  document.getElementById("closeCall").focus();
}
document.getElementById("closeCall").onclick=closeCallModal;
document.getElementById("callBox").onclick=e=>{ if(e.target.id==="callBox") closeCallModal(); };
document.addEventListener("keydown",e=>{
  const box=document.getElementById("callBox");
  if(!box.classList.contains("on")) return;
  if(e.key==="Escape"){ e.preventDefault(); closeCallModal(); return; }
  if(e.key!=="Tab") return;
  const f=[...box.querySelectorAll("button,[href],input,select,textarea,[tabindex]:not([tabindex='-1'])")]
    .filter(x=>!x.disabled);
  if(!f.length) return;
  const first=f[0], last=f[f.length-1];
  if(e.shiftKey && document.activeElement===first){ e.preventDefault(); last.focus(); }
  else if(!e.shiftKey && document.activeElement===last){ e.preventDefault(); first.focus(); }
});
document.getElementById("copyIn").onclick=()=>navigator.clipboard.writeText(openText.in);
document.getElementById("copyOut").onclick=()=>navigator.clipboard.writeText(openText.out);
document.getElementById("project").onchange=()=>{ taskFilter=""; const u=new URL(location.href);
  u.searchParams.delete("run"); history.replaceState(null,"",u); load(); };
function setView(v){
  const cards=v==="cards";
  document.body.classList.toggle("cards",cards);
  for(const [id,on] of [["viewTable",!cards],["viewCards",cards]]){
    const b=document.getElementById(id); b.classList.toggle("on",on);
    b.setAttribute("aria-pressed",String(on));
  }
  localStorage.setItem("aidt.view",v);
}
document.getElementById("viewTable").onclick=()=>setView("table");
document.getElementById("viewCards").onclick=()=>setView("cards");
setView(localStorage.getItem("aidt.view") || (window.matchMedia("(max-width:720px)").matches?"cards":"table"));
function connectEvents(){
  if(!window.EventSource) return;
  const t=new URLSearchParams(location.search).get("token")||"";
  const es=new EventSource("/api/events/stream?token="+encodeURIComponent(t));
  let timer=null;
  es.addEventListener("change",()=>{
    if(timer) return;
    timer=setTimeout(()=>{ timer=null; if(document.visibilityState==="visible") load(); },300);
  });
}
connectEvents();
load(); setInterval(load,5000);
