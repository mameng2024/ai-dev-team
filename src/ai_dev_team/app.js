const TOKEN = new URLSearchParams(location.search).get("token");
const H = {"X-Token": TOKEN, "Content-Type": "application/json"};
const $ = id => document.getElementById(id);
const L = (kind,key)=>AIDT.label(kind,key);
const STATUS = AIDT.words.status, JOBST = AIDT.words.job;
const finishedSeen = new Set();
let ov = {projects:[], problems:[]}, current = localStorage.getItem("aidt.project") || "", jobId = null, since = 0, jobsCache = [];

function el(tag, attrs={}, ...kids){ const e=document.createElement(tag);
  for (const [k,v] of Object.entries(attrs)) { if(k==="class") e.className=v; else if(k.startsWith("on")) e[k]=v; else if(v!=null) e.setAttribute(k,v); }
  for (const k of kids.flat()) e.append(k?.nodeType ? k : document.createTextNode(k ?? "")); return e; }
function toast(msg){ const t=$("toast"); t.textContent=msg; t.style.display="block"; clearTimeout(t._h); t._h=setTimeout(()=>t.style.display="none",4000); }
function lockBadge(){ return el("span",{class:"lock-badge"},"需先完成 ①"); }
async function api(path, body){
  const r = await fetch(path, body===undefined ? {headers:H} : {method:"POST", headers:H, body:JSON.stringify(body)});
  const d = await r.json().catch(()=>({}));
  if(!r.ok) throw Object.assign(new Error(d.error || ("HTTP "+r.status)), {status:r.status, data:d});
  return d;
}

// ---------- tabs
document.querySelectorAll(".tabs button").forEach(b => b.onclick = () => showTab(b.dataset.tab));
function showTab(tab){
  document.querySelectorAll(".tabs button").forEach(x=>x.classList.toggle("on", x.dataset.tab===tab));
  $("runView").classList.toggle("on", tab==="run");
  $("boardView").classList.toggle("on", tab==="board");
  $("settingsView").classList.toggle("on", tab==="settings");
  const q = "token="+encodeURIComponent(TOKEN)+"&embed=1";
  if(tab==="board"){
    if(!$("boardFrame").src) $("boardFrame").src = "/dashboard?"+q+(current?"&project="+encodeURIComponent(current):"");
    else syncBoardProject();
  }
  if(tab==="settings"){
    if(!$("settingsFrame").src) $("settingsFrame").src = "/settings?"+q;
    else $("settingsFrame").contentWindow?.postMessage({type:"aidt-change"}, location.origin);
  }
  if(tab==="run"){ refresh(); pollFlow(); }
}

// ---------- command palette (Cmd/Ctrl+K)
function gotoSetting(hash){
  const f=$("settingsFrame"), q="token="+encodeURIComponent(TOKEN)+"&embed=1";
  const fresh=!f.src;
  if(fresh) f.src="/settings?"+q+hash;
  showTab("settings");
  if(!fresh) setTimeout(()=>f.contentWindow?.postMessage({type:"aidt-nav",hash},location.origin),80);
}
function cmdkItems(){
  const items=[];
  const view=(tab,ttl,kw)=>items.push({cat:"视图",ttl,kw,run:()=>showTab(tab)});
  view("run","项目与运行","run yunxing 运行 总览");
  view("board","看板","board kanban 看板 任务");
  view("settings","模型设置","settings shezhi 设置 模型");
  const secs=[["#checkbox","设置 · 检查结果","checks jiancha 检查"],
    ["#sec-agents","设置 · Agent 模型","agents model 模型 角色"],
    ["#sec-routing","设置 · 复杂度路由","routing 复杂度 路由"],
    ["#sec-executors","设置 · 执行器","executors opencode omp 执行器"],
    ["#sec-providers","设置 · 厂商与 API Key","providers key 厂商 密钥"],
    ["#sec-defaults","设置 · 运行参数","defaults 参数"],
    ["#sec-history","设置 · 历史数据","history 历史 清理"]];
  for(const [hash,ttl,kw] of secs) items.push({cat:"设置",ttl,kw,run:()=>gotoSetting(hash)});
  for(const p of ov.projects||[]) items.push({cat:"项目",ttl:p.name||p.id,kw:(p.id+" "+(p.repo_path||"")),run:()=>{
    current=p.id; localStorage.setItem("aidt.project",p.id); renderAll(true); syncBoardProject(); showTab("run"); }});
  if(typeof flowData!=="undefined" && flowData){
    const busy=[];
    for(const [r,info] of Object.entries(flowData.roles||{})) if(info.thinking) busy.push([r, info.task_title||"进行中"]);
    for(const d of flowData.developers||[]) if(d.thinking) busy.push([d.id, d.task_title||"进行中"]);
    for(const [who,ttl] of busy) items.push({cat:"任务",ttl:`${who}：${ttl}`,kw:"task running 任务 执行中",run:()=>showTab("run")});
  }
  items.push({cat:"动作",ttl:"刷新数据",kw:"refresh shuaxin 刷新",run:()=>{ refresh(); pollFlow(); }});
  items.push({cat:"动作",ttl:"新建任务（去运行页填写需求）",kw:"new task plan 新建 任务 需求",run:()=>{ showTab("run"); setTimeout(()=>$("req")?.focus(),60); }});
  return items;
}
const cmdkState={items:[],shown:[],idx:0};
function cmdkRender(){
  const q=$("cmdkInput").value.trim().toLowerCase();
  const shown=cmdkState.items.filter(it=>!q || (it.ttl+" "+it.kw).toLowerCase().includes(q)).slice(0,14);
  cmdkState.shown=shown; cmdkState.idx=Math.min(cmdkState.idx, Math.max(0,shown.length-1));
  const list=$("cmdkList"); list.innerHTML="";
  if(!shown.length){ list.append(el("div",{class:"cmdk-empty"},"没有匹配项")); return; }
  shown.forEach((it,i)=>{
    const row=el("div",{class:"cmdk-item"+(i===cmdkState.idx?" on":"")},
      el("span",{class:"cat"},it.cat), el("span",{class:"ttl"},it.ttl));
    row.addEventListener("mousemove",()=>{ if(cmdkState.idx!==i){ cmdkState.idx=i; cmdkRender(); } });
    row.addEventListener("click",()=>cmdkRun(i));
    list.append(row);
  });
}
function cmdkRun(i){ const it=cmdkState.shown[i]; if(!it) return; cmdkClose(); it.run(); }
function cmdkOpen(){
  cmdkState.items=cmdkItems(); cmdkState.idx=0;
  $("cmdk").hidden=false; $("cmdkInput").value=""; cmdkRender();
  setTimeout(()=>$("cmdkInput").focus(),0);
}
function cmdkClose(){ $("cmdk").hidden=true; }
$("cmdkBtn").onclick=cmdkOpen;
$("cmdk").addEventListener("click",e=>{ if(e.target.id==="cmdk") cmdkClose(); });
$("cmdkInput").addEventListener("input",()=>{ cmdkState.idx=0; cmdkRender(); });
$("cmdkInput").addEventListener("keydown",e=>{
  if(e.key==="ArrowDown"){ e.preventDefault(); cmdkState.idx=Math.min(cmdkState.idx+1, cmdkState.shown.length-1); cmdkRender(); }
  else if(e.key==="ArrowUp"){ e.preventDefault(); cmdkState.idx=Math.max(cmdkState.idx-1,0); cmdkRender(); }
  else if(e.key==="Enter"){ e.preventDefault(); cmdkRun(cmdkState.idx); }
});
document.addEventListener("keydown",e=>{
  if((e.metaKey||e.ctrlKey) && e.key.toLowerCase()==="k"){ e.preventDefault(); $("cmdk").hidden ? cmdkOpen() : cmdkClose(); }
  else if(e.key==="Escape" && !$("cmdk").hidden) cmdkClose();
});
// ---------- resizable side columns (widths persist)
(function(){
  const rv=$("runView"); if(!rv) return;
  for(const [prop,key] of [["--colL","aidt.colL"],["--colR","aidt.colR"]]){
    const v=localStorage.getItem(key); if(v) rv.style.setProperty(prop, v+"px");
  }
  let rafPending=false;
  const redrawEdges=()=>{ if(rafPending) return; rafPending=true;
    requestAnimationFrame(()=>{ rafPending=false; if(flowData) renderEdges(flowData); }); };
  const drag=(id, prop, key, sel, min, max, invert)=>{
    const h=$(id); if(!h) return;
    h.addEventListener("pointerdown", e=>{
      e.preventDefault(); h.classList.add("on"); h.setPointerCapture(e.pointerId);
      const startX=e.clientX, startW=rv.querySelector(sel).offsetWidth;
      const move=ev=>{ const dw=invert ? startX-ev.clientX : ev.clientX-startX;
        rv.style.setProperty(prop, Math.min(max, Math.max(min, startW+dw))+"px"); redrawEdges(); };
      const up=()=>{ h.classList.remove("on");
        h.removeEventListener("pointermove",move); h.removeEventListener("pointerup",up);
        localStorage.setItem(key, parseInt(getComputedStyle(rv).getPropertyValue(prop))||""); };
      h.addEventListener("pointermove",move); h.addEventListener("pointerup",up);
    });
  };
  drag("dragL","--colL","aidt.colL",".left",200,460,false);
  drag("dragR","--colR","aidt.colR",".right",300,620,true);
})();
$("keysClose").onclick=()=>{ $("keysHelp").hidden=true; };
$("keysHelp").addEventListener("click",e=>{ if(e.target.id==="keysHelp") $("keysHelp").hidden=true; });
document.addEventListener("keydown",e=>{
  if(e.key==="Escape" && !$("keysHelp").hidden){ $("keysHelp").hidden=true; return; }
  const tag=(e.target.tagName||"").toLowerCase();
  if(tag==="input"||tag==="textarea"||tag==="select"||e.target.isContentEditable) return;
  if(e.metaKey||e.ctrlKey||e.altKey) return;
  if(e.key==="1") showTab("run");
  else if(e.key==="2") showTab("board");
  else if(e.key==="3") showTab("settings");
  else if(e.key==="?") $("keysHelp").hidden = !$("keysHelp").hidden;
});

// ---------- overview
let lastOvAt = 0, netErrs = 0;
function markNet(ok){
  netErrs = ok ? 0 : netErrs + 1;
  const b = $("connBanner");
  if(b) b.hidden = netErrs < 2;
}
async function refresh(){
  if(document.visibilityState==="hidden") return;   // don't spawn git just for a hidden tab
  lastOvAt = Date.now();
  try { ov = await api("/api/overview"); ovLoaded = true; markNet(true); } catch(e){ markNet(false); return; }
  const ready = $("ready");
  if(ov.problems.length){ ready.className="pill warn"; ready.textContent=`还差 ${ov.problems.length} 项设置`; }
  else { ready.className="pill"; ready.textContent="已就绪"; }
  ready.onclick = () => showTab("settings");
  if(!ov.projects.find(p=>p.id===current)) current = ov.projects[0]?.id || "";
  renderAll();
  loadDraft();
  loadTimeline();
}
let tlSig = "", tlItems = [];
function timelineText(it){
  const p = it.payload || {}, title = it.task_title || it.task_id || "";
  const st = s => STATUS[s] || s;
  switch(it.event_type){
    case "TASK_TRANSITION": return `任务「${title}」${st(p.from)} → ${st(p.to)}${p.reason ? "（"+p.reason+"）" : ""}`;
    case "TASK_CREATED": return `新建任务「${title}」`;
    case "PLAN_SAVED": return `计划已保存（${p.tasks ?? "?"} 个任务${p.cancelled?.length ? "，取消 "+p.cancelled.length+" 个旧任务" : ""}）`;
    case "ACCEPTANCE_MANAGER": return `Manager 验收：${p.verdict || ""}`;
    case "ACCEPTANCE_HUMAN": return `人工验收：${p.verdict === "APPROVED" ? "通过" : p.verdict === "REJECTED" ? "打回" : p.verdict || ""}`;
    case "ACCEPTANCE_STARTED": return "整体验收开始";
    case "ACCEPTANCE_ENDED": return "整体验收结束";
    case "MANAGER_REPLAN": return `Manager 重新规划（${p.cause || "执行失败"}）`;
    case "DEPENDENCY_BLOCKED": return `任务「${title}」的下游被阻塞（上游 ${st(p.upstream_status)}）`;
    case "VERIFICATION_PASSED": return `任务「${title}」验证通过`;
    case "PROJECT_CREATED": return "项目已创建";
    default: return it.event_type;
  }
}
// ----- timeline replay: scrub the activity feed, see task states at that moment
let replayOn = false;
function applyReplay(){
  const bar = $("replayBar"); if(!bar) return;
  const range = $("replayRange");
  const chrono = [...tlItems].reverse();  // oldest first
  const v = Math.min(Number(range.value), chrono.length - 1);
  const states = {};
  for(let i = 0; i <= v; i++){
    const it = chrono[i];
    if(it.event_type === "TASK_TRANSITION" && it.task_id)
      states[it.task_id] = {title: it.task_title || it.task_id, to: it.payload?.to};
    else if(it.event_type === "TASK_CREATED" && it.task_id)
      states[it.task_id] = {title: it.task_title || it.task_id, to: "PENDING"};
  }
  $("replayTime").textContent = chrono[v] ? ("回放到 " + (chrono[v].created_at || "").slice(5, 16)) : "";
  const strip = $("replayStates"); strip.innerHTML = "";
  const entries = Object.entries(states);
  if(!entries.length) strip.append(el("span",{class:"hint"},"这个时刻还没有任务状态变化"));
  for(const [, s] of entries)
    strip.append(el("span",{class:"replay-state"}, `${s.title}：${STATUS[s.to] || s.to || ""}`));
  const rows = $("timeline")?.querySelectorAll(".tl-row") || [];
  rows.forEach((row, j)=>{ const inc = (tlItems.length - 1 - j) <= v;
    row.classList.toggle("tl-on", replayOn && inc);
    row.classList.toggle("tl-off", replayOn && !inc); });
}
function setReplay(on){
  replayOn = on;
  const bar = $("replayBar"); if(!bar) return;
  bar.hidden = !on;
  if(on){
    const range = $("replayRange");
    range.max = String(Math.max(tlItems.length - 1, 0));
    range.value = range.max;
    applyReplay();
  } else {
    for(const row of $("timeline")?.querySelectorAll(".tl-row") || [])
      row.classList.remove("tl-on", "tl-off");
  }
}
$("replayBtn")?.addEventListener("click", ()=>{
  if(tlItems.length < 2){ toast("活动记录太少，还不能回放"); return; }
  // Jump to the activity tab so the highlighted feed is visible.
  document.querySelector('.records-tabs button[data-rtab="activity"]')?.click();
  setReplay(true);
});
$("replayExit")?.addEventListener("click", ()=>setReplay(false));
$("replayRange")?.addEventListener("input", applyReplay);

async function loadTimeline(){
  const box = $("timeline"); if(!box || !current) return;
  try {
    const r = await api("/api/timeline?project="+encodeURIComponent(current));
    const sig = JSON.stringify((r.items||[]).map(i=>i.id));
    if(sig === tlSig) return;
    tlSig = sig;
    tlItems = r.items || [];
    box.innerHTML = "";
    if(!r.items?.length){ box.append(el("div",{class:"hint"},"还没有活动记录。")); return; }
    for(const it of r.items){
      const row = el("div",{class:"tl-row"+(it.task_id?" click":"")},
        el("span",{class:"tl-dot"}),
        el("span",{class:"tl-time"}, (it.created_at||"").slice(5,16)),
        el("span",{class:"tl-text"}, timelineText(it)));
      if(it.task_id) row.onclick = () => openTaskOnBoard(it.task_id);
      box.append(row);
    }
    if(replayOn) applyReplay();
  } catch(e){ /* timeline is optional chrome */ }
}
let draftState = null, draftSig = "", draftEdits = {}, draftRemoved = new Set();
async function loadDraft(){
  if(!current) { draftState = null; return; }
  try {
    const r = await api("/api/plan/draft?project="+encodeURIComponent(current));
    const sig = JSON.stringify(r.draft);
    if(sig === draftSig) return;
    draftSig = sig; draftState = r.draft;
    draftEdits = {}; draftRemoved = new Set();
    renderAll(true);
  } catch(e){ /* draft panel is optional chrome */ }
}
let lastKey = "";
function saveOpenDetails(root){
  return new Set([...root.querySelectorAll("details[data-det-key][open]")].map(d=>d.dataset.detKey));
}
function restoreOpenDetails(root, open){
  if(!open.size) return;
  for(const d of root.querySelectorAll("details[data-det-key]")) if(open.has(d.dataset.detKey)) d.open = true;
}
function renderAll(force){
  const key = JSON.stringify([ov, current, jobsCache.filter(j=>j.status==="running").map(j=>j.id)]);
  if(!force && key===lastKey) return;
  const active = document.activeElement?.id;
  renderProjects();
  if(!force && (active==="req" || active==="accnote"
      || document.activeElement?.classList?.contains("draft-title"))) return;
  lastKey = key;
  renderDetail();
}
let ovLoaded = false;
function renderProjects(){
  const drawer = $("addProjDrawer");
  if(drawer && ovLoaded){
    if(!drawer.dataset.bound){
      drawer.dataset.bound="1";
      drawer.querySelector("summary")?.addEventListener("click",()=>{ drawer.dataset.userToggled="1"; });
    }
    if(!drawer.dataset.userToggled) drawer.open = !ov.projects.length;
  }
  const box=$("projects"); box.innerHTML="";
  if(!ov.projects.length){ box.append(el("div",{class:"empty"},"还没有项目，先在下面添加一个。")); return; }
  for(const p of ov.projects){
    const c=p.counts||{}, done=c.COMPLETED||0;
    box.append(el("div",{class:"proj"+(p.id===current?" on":""), onclick:()=>{current=p.id; localStorage.setItem("aidt.project",p.id); $("req") && ($("req").id="req-old"); renderAll(true); syncBoardProject();}},
      el("b",{},p.name||p.id), el("div",{class:"path"},p.repo_path),
      el("div",{class:"mini"}, el("span",{},`任务 ${p.total}`), el("span",{},`完成 ${done}`),
        (c.BLOCKED? el("span",{class:"c-err"},`阻塞 ${c.BLOCKED}`):""),
        p.integration?.commits?.length ? el("span",{},`待你合并 ${p.integration.commits.filter(x=>x.includes("Merge ")).length}`):"")));
  }
}
function busy(kind){ return jobsCache.some(j=>j.status==="running" && j.project===current && (!kind || j.kind===kind)); }
async function approveDraft(andRun){
  const d = draftState; if(!d) return;
  const tasks = d.tasks.filter(t=>!draftRemoved.has(t.id))
    .map(t=>({id:t.id, title:(draftEdits[t.id] ?? t.title)}));
  try {
    const r = await api("/api/plan/approve",{project:current, tasks});
    toast(`已批准计划，保存 ${r.saved} 个任务`);
    draftState = null; draftSig = ""; draftEdits = {}; draftRemoved = new Set();
    refresh();
    if(andRun) start("run",{project:current, mode:"opencode"});
  } catch(e){ toast("批准失败："+e.message); }
}
async function discardDraft(){
  try { await api("/api/plan/discard",{project:current});
    draftState = null; draftSig = ""; draftEdits = {}; draftRemoved = new Set();
    toast("草稿已丢弃"); renderAll(true);
  } catch(e){ toast("丢弃失败："+e.message); }
}
const foldState = new Map();
function foldable(card, key, startFolded){
  const h = card.querySelector("h3"); if(!h) return card;
  const folded = foldState.has(key) ? foldState.get(key) : startFolded;
  if(folded) card.classList.add("folded");
  h.classList.add("fold-head");
  const chev = el("span",{class:"fold-chev"});
  chev.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m9 6 6 6-6 6"/></svg>';
  h.append(chev);
  h.addEventListener("click",()=>{ foldState.set(key, card.classList.toggle("folded")); });
  return card;
}
function renderDetail(){
  const box=$("detail");
  const openDet = saveOpenDetails(box);
  const keepReq = $("req")?.dataset.project===current ? $("req").value : undefined;
  box.innerHTML="";
  if(ov.problems.length){
    box.append(el("div",{class:"alert-bar"},
      el("strong",{},"开始前还需要"),
      el("ul",{}, ov.problems.map(p=>el("li",{},p))),
      el("div",{class:"alert-actions"},
        el("button",{class:"btn btn-sm primary",onclick:()=>showTab("settings")},"去模型设置"),
        el("button",{class:"btn btn-sm",onclick:()=>start("opencode_check")},"检查 OpenCode"),
        el("button",{class:"btn btn-sm",onclick:()=>start("config_check")},"检查配置"))));
  }
  const p = ov.projects.find(x=>x.id===current);
  if(!p){ box.append(el("div",{class:"card empty"},"添加项目后，在这里写需求、规划、开始开发。")); return; }
  const running = busy();
  const c = p.counts||{};
  const planned = (p.total||0) > 0;
  const devDisabled = running || !planned;
  box.append(el("div",{class:"card"},
    el("h3",{},`${p.name||p.id} · 主分支 ${p.default_branch}`),
    p.repo_ok ? "" : el("div",{class:"problems"},el("li",{},"仓库路径不存在了，请重新添加项目")),
    el("div",{class:"mini"}, Object.entries(c).map(([k,v])=>el("span",{},`${STATUS[k]||k} ${v}`)))));
  if(draftState){
    const d = draftState;
    const panel = el("div",{class:"card draft-card"});
    panel.append(el("h3",{},"待批准的计划草稿",
      el("span",{class:"pill warn"},"待你批准")));
    if(d.summary) panel.append(el("div",{class:"hint"}, d.summary));
    panel.append(el("div",{class:"hint"},"需求："+d.request));
    const list = el("div",{class:"draft-list"});
    for(const t of d.tasks){
      if(draftRemoved.has(t.id)) continue;
      const inp = el("input",{class:"draft-title", value: draftEdits[t.id] ?? t.title});
      inp.oninput = () => { draftEdits[t.id] = inp.value; };
      list.append(el("div",{class:"draft-row"},
        el("span",{class:"mono draft-id"}, t.id.split(":").pop()),
        inp,
        t.dependencies?.length ? el("span",{class:"hint draft-deps"},"依赖 "+t.dependencies.map(x=>x.split(":").pop()).join(", ")) : "",
        el("button",{class:"btn btn-sm danger",onclick:()=>{ draftRemoved.add(t.id); renderAll(true); }},"删除")));
    }
    panel.append(list);
    const keptCount = d.tasks.length - draftRemoved.size;
    panel.append(el("div",{class:"row",style:"margin-top:10px"},
      el("button",{class:"btn primary",disabled:running||!keptCount?"":null,onclick:()=>approveDraft(true)},"批准并开始开发"),
      el("button",{class:"btn",disabled:running||!keptCount?"":null,onclick:()=>approveDraft(false)},"仅批准"),
      el("button",{class:"btn danger",onclick:()=>{ if(confirm("丢弃这份计划草稿？")) discardDraft(); }},"丢弃草稿"),
      el("span",{class:"hint"},`批准后保存 ${keptCount} 个任务`)));
    box.append(panel);
  }

  const req = el("textarea",{id:"req",placeholder:"例如：给 MiniTot 增加夜间模式，设置页可以切换，默认跟随系统"});
  req.dataset.project = current;
  req.value = keepReq ?? (localStorage.getItem("aidt.req."+current) || "");
  req.oninput = () => localStorage.setItem("aidt.req."+current, req.value);
  const stepsGrid = el("div",{class:"steps-grid"});
  const integ = p.integration, acc = p.acceptance || {};
  const started = ["ASSIGNED","RUNNING","TESTING","REVIEWING","REWORK","MERGE_QUEUED","COMPLETED","BLOCKED","FAILED"]
    .some(k=>c[k]);
  const gsSteps = [
    ["添加项目", true],
    ["生成计划（草稿批准后写入看板）", !!(planned || draftState)],
    ["开始开发", started],
    ["任务完成并进入集成", (c.COMPLETED||0) > 0 || (integ?.commits||0) > 0],
    ["整体验收", !!acc.status],
  ];
  const gsDone = gsSteps.filter(s=>s[1]).length;
  if(gsDone < gsSteps.length){
    const gs = el("div",{class:"card gs-card"});
    gs.append(el("h3",{},"快速上手", el("span",{class:"pill"},`${gsDone}/${gsSteps.length}`)));
    gs.append(el("div",{class:"gs-list"}, gsSteps.map(([label, done])=>
      el("div",{class:"gs-row"+(done?" done":"")},
        el("span",{class:"gs-ic"}, done ? "✓" : "○"), el("span",{},label)))));
    box.append(gs);
  }
  stepsGrid.append(foldable(el("div",{class:"card"+(planned?"":" step-current")}, el("h3",{},"① 写需求，让 Manager 和 Architect 规划"), req,
    el("div",{class:"row",style:"margin-top:10px"},
      el("button",{class:"btn primary",disabled:running?"":null,onclick:()=>start("plan",{project:p.id,request:req.value,draft:true})},"生成计划草稿")),
    el("div",{class:"hint"},"规划会调用 Manager 和 Architect 模型，先生成一份可编辑的草稿；你批准后才写入看板并开始开发。")), "s1", !!planned));

  stepsGrid.append(foldable(el("div",{class:"card"+(planned?"":" step-locked")}, el("h3",{},"② 开发", planned?"":lockBadge()),
    el("div",{class:"row"},
      el("button",{class:"btn primary",disabled:devDisabled?"":null,onclick:()=>start("run",{project:p.id,mode:"opencode"})},"开始正式开发"),
      el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>start("merge",{project:p.id})},"处理合并队列"),
      el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>start("recover")},"恢复中断任务"),
      el("button",{class:"btn",disabled:(devDisabled||!c.BLOCKED)?"":null,onclick:()=>{ if(confirm("把最新计划里阻塞的任务重新排队？旧计划的任务不受影响。")) start("retry_blocked",{project:p.id}); }},"重试阻塞任务")),
    el("div",{class:"hint"}, (planned ? "OpenCode 在独立 worktree 写代码，测试、审核后合并到集成分支；main 不会被改动。" : "先完成第①步：写出需求并点击“规划并保存任务”，这里才会启用。")
      + (ov.concurrency ? ` 有效并发 ${ov.concurrency.effective}（配置 ${ov.concurrency.configured}，Developer ${ov.concurrency.developers}${ov.concurrency.provider_limit!=null?`，提供商限制 ${ov.concurrency.provider_limit}`:""}）。` : "")
      + (ov.process_probe === false ? " 系统进程探测不可用：中断的租约只会在到期后恢复。" : "")),
    running ? el("div",{class:"hint"},"这个项目正在执行操作，结束或停止后才能开始新的。") : ""), "s2", false));

  const accCard = foldable(acceptanceCard(p, running, planned), "s3", acc.status==="APPROVED");
  accCard.id = "acceptCard";
  stepsGrid.append(accCard);

  const canMerge = acc.status==="APPROVED" && !running;
  stepsGrid.append(foldable(el("div",{class:"card"+(planned?"":" step-locked")}, el("h3",{},"④ 检查集成分支，合并到 main", planned?"":lockBadge()),
    integ && integ.commits.length ? [
      acc.status!=="APPROVED" && acc.status!=="NO_PLAN" ? el("div",{class:"problems"},el("li",{},"还没通过人工验收，验收通过后才能合并。")) : "",
      el("div",{class:"row"}, el("span",{},"集成分支 "),
        el("button",{class:"linkish",title:"查看相对 main 的全部改动",onclick:()=>showIntegrationDiff(p)},integ.branch)),
      el("div",{class:"commits"}, integ.commits.map(x=>el("div",{},x))),
      el("div",{class:"row",style:"margin-top:8px;justify-content:flex-start"},
        el("button",{class:"btn primary",disabled:canMerge?null:"",title:canMerge?"":"人工验收通过后可用",
          onclick:()=>{ if(confirm(`把 ${integ.branch} 合并到 ${p.default_branch||"main"}？\n要求主仓库在 ${p.default_branch||"main"} 分支且没有未提交的改动；有冲突会自动取消。`)) start("merge_main",{project:p.id}); }},
          "合并到 "+(p.default_branch||"main")),
        el("button",{class:"btn",title:"查看相对 main 的全部改动",onclick:()=>showIntegrationDiff(p)},"查看 diff"))
    ] : el("div",{class:"empty"}, planned ? (integ ? "集成分支没有未合并到 main 的提交。" : "还没有完成合并的任务。") : "先完成第①步：规划并保存任务，然后开始开发。")), "s4", planned && !(integ && integ.commits.length)));
  box.append(stepsGrid);
  restoreOpenDetails(box, openDet);
}

function trapFocus(mask, onEscape){
  const prev = document.activeElement;
  const items = () => [...mask.querySelectorAll('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')].filter(x=>!x.disabled && x.offsetParent!==null);
  (items()[0] || mask).focus();
  const onKey = (e) => {
    if(e.key === "Escape"){ e.preventDefault(); onEscape(); return; }
    if(e.key !== "Tab") return;
    const f = items(); if(!f.length) return;
    const first = f[0], last = f[f.length-1];
    if(e.shiftKey && document.activeElement === first){ e.preventDefault(); last.focus(); }
    else if(!e.shiftKey && document.activeElement === last){ e.preventDefault(); first.focus(); }
  };
  document.addEventListener("keydown", onKey);
  return () => { document.removeEventListener("keydown", onKey);
    if(prev && prev.focus) prev.focus(); };
}
let diffRelease=null;
function closeDiff(){
  $("diffMask").hidden=true;
  if(diffRelease){ diffRelease(); diffRelease=null; }
}
async function showIntegrationDiff(p){
  const mask=$("diffMask"), files=$("diffFiles"), body=$("diffBody");
  $("diffTitle").textContent = `${p.integration.branch} → ${p.default_branch||"main"}`;
  files.innerHTML=""; body.textContent="加载中…"; mask.hidden=false;
  diffRelease = trapFocus(mask, closeDiff);
  let d;
  try { d = await api("/api/integration/diff?project="+encodeURIComponent(p.id)); }
  catch(e){ body.textContent = "读取失败：" + e.message; return; }
  const n = (x)=> x==null ? "二进制" : x;
  files.append(el("div",{},`${d.files.length} 个文件`));
  for(const f of d.files) files.append(el("div",{}, el("span",{class:"add"},`+${n(f.added)} `), el("span",{class:"del"},`-${n(f.removed)} `), f.path));
  body.innerHTML="";
  if(!d.patch){ body.textContent="没有改动。"; return; }
  for(const line of d.patch.split("\n")){
    const c = line.startsWith("diff --git") ? "f" : line.startsWith("@@") ? "h"
      : line.startsWith("+") && !line.startsWith("+++") ? "a" : line.startsWith("-") && !line.startsWith("---") ? "d" : "";
    const s = document.createElement("span"); if(c) s.className=c; s.textContent = line + (c ? "" : "\n"); body.append(s);
  }
  if(d.truncated) body.append(el("div",{class:"h"},"…太长，只显示了前一部分。"));
}
$("diffClose").onclick = closeDiff;
$("diffMask").onclick = (e)=>{ if(e.target.id==="diffMask") closeDiff(); };

const ACC = AIDT.words.acceptance;
const CRIT = Object.fromEntries(Object.entries(AIDT.colors).map(([k,v])=>[k,[AIDT.label("criterion",k),v]]));
const BY = AIDT.words.decidedBy;
function acceptanceCard(p, running, planned){
  const acc = p.acceptance || {status:"NO_PLAN"};
  const card = el("div",{class:"card"+(planned?"":" step-locked")}, el("h3",{},"③ 整体验收", planned?"":lockBadge()),
    el("div",{class:"mini"}, el("span",{},ACC[acc.status]||acc.status), acc.stale? el("span",{class:"c-warn"},"集成分支有新改动，需要重新验收"):""));
  if(acc.progress?.running){
    const STEP={tests:"跑测试",commands:"跑验收命令",contract:"校验契约",changes:"汇总改动",manager:"Manager 逐条对照",report:"生成报告"};
    const since = acc.progress.since ? new Date(acc.progress.since.replace(" ","T")+"Z").toLocaleTimeString("zh-CN",{hour12:false}) : "";
    card.append(el("div",{class:"hint"},"正在进行："+(STEP[acc.progress.step]||"准备中")+(since?" · 开始于 "+since:"")));
  }
  if(acc.status==="NO_PLAN"){ card.append(el("div",{class:"hint"}, planned ? "用“规划并保存任务”后，这里会列出完成标准和检查方式。" : "先完成第①步：规划并保存任务，这里才会显示验收标准。")); return card; }
  if(acc.status==="IN_PROGRESS"){ card.append(el("div",{class:"hint"},`还有 ${acc.pending.length} 个任务没完成：${acc.pending.join(", ")}`)); return card; }
  card.append(el("div",{class:"hint"},"先由程序在集成分支跑检查命令和全部测试，Manager 再逐条对照完成标准；没证据的不会算通过，看不出来的交给你。"));
  if(acc.checks?.length){
    const det=el("details",{class:"more","data-det-key":"acc-checks:"+p.id},el("summary",{},"将执行的验收检查（完整命令）"));
    for(const chk of acc.checks) det.append(el("div",{class:"mono",style:"padding:3px 0;white-space:pre-wrap"},
      chk.kind==="command" ? "$ "+chk.display : "人工："+chk.display));
    card.append(det);
  }
  card.append(el("div",{class:"row",style:"margin:8px 0"},
    el("button",{class:"btn"+(acc.status==="NEEDS_MANAGER_CHECK"?" primary":""),disabled:running?"":null,onclick:()=>start("acceptance",{project:p.id})},
      acc.manager ? "重新做 Manager 验收" : "开始 Manager 验收")));
  const m = acc.manager?.payload;
  if(acc.check_results?.length){
    const det=el("details",{class:"more","data-det-key":"acc-results:"+p.id},el("summary",{},"验收命令执行结果（输出）"));
    for(const r of acc.check_results){
      const ok = r.refused ? false : (!r.timed_out && r.exit_code===0);
      det.append(el("div",{class:"mono",style:"padding:3px 0"},
        el("b",{class:ok?"c-ok":"c-err"},(ok?"✓ ":"✗ ")+r.command),
        el("span",{class:"c-mute"},r.refused?` · 未执行：${r.refused}`
          :` · 退出码 ${r.exit_code}${r.timed_out?" · 超时":""} · ${(r.duration_s||0).toFixed(1)}s`),
        (!ok && r.output_tail) ? el("pre",{class:"out"},r.output_tail) : ""));
    }
    card.append(det);
  }
  if(m && !acc.stale){
    card.append(el("div",{class:"mini"}, el("span",{},`测试 ${m.tests_passed?"通过":"未通过"}`), m.manager_model_ok? "" : el("span",{class:"c-warn"},"Manager 模型没有响应，只有程序检查结果")));
    card.append(el("div",{class:"col",style:"gap:6px;margin-top:6px"}, m.criteria.map(c=>{
      const [txt,color] = CRIT[c.status];
      return el("div",{class:"step"},
        el("b",{},c.criterion),
        el("p",{}, el("span",{style:`color:${color};font-weight:600`},txt), ` · ${BY[c.decided_by]||c.decided_by}`),
        c.evidence? el("p",{class:"acc-evidence"},c.evidence.slice(0,600)) : "",
        c.status==="needs_human" && c.how_to_verify ? el("p",{},"怎么验："+c.how_to_verify) : "");
    })));
    if(m.summary) card.append(el("p",{},"Manager："+m.summary));
    if(m.human_focus?.length) card.append(el("ul",{}, m.human_focus.map(x=>el("li",{},x))));
    if(m.screenshots?.length){
      const q = "token="+encodeURIComponent(TOKEN)+"&project="+encodeURIComponent(p.id);
      card.append(el("div",{class:"row acc-shots"}, m.screenshots.slice(0,12).map(s=>{
        const url = "/api/acceptance/file?"+q+"&path="+encodeURIComponent(s);
        return el("a",{href:url,target:"_blank",title:s}, el("img",{src:url,class:"acc-shot"}));
      })));
    }
    if(acc.status==="GAPS" && m.follow_ups?.length)
      card.append(el("div",{class:"problems"}, m.follow_ups.map(f=>el("li",{},f.slice(0,300)))));
  }
  if(["AWAITING_HUMAN","GAPS","APPROVED","REJECTED"].includes(acc.status) && !acc.stale){
    const note = el("textarea",{id:"accnote",placeholder:"打回时写清楚哪里不对，会变成下一轮规划的需求；通过时可留空"});
    note.value = localStorage.getItem("aidt.accnote."+p.id) || "";
    note.oninput = () => localStorage.setItem("aidt.accnote."+p.id, note.value);
    card.append(el("label",{},"你的验收意见"), note,
      el("div",{class:"row",style:"margin-top:8px"},
        el("button",{class:"btn primary",disabled:running?"":null,onclick:()=>{
          const force = acc.status==="GAPS";
          if(force && !confirm("Manager 发现了缺口，仍然验收通过？")) return;
          start("accept",{project:p.id,note:note.value,force}); }},"验收通过"),
        el("button",{class:"btn danger",disabled:running?"":null,onclick:()=>{
          if(note.value.trim().length<2){ toast("请先写下哪里不对"); return; }
          if(confirm("打回并让 Manager 和 Architect 规划新任务？")) start("reject",{project:p.id,note:note.value,replan:true}); }},"打回并生成新任务")));
    if(acc.human) card.append(el("div",{class:"hint"},`上次决定：${acc.human.verdict==="APPROVED"?"通过":"打回"}${acc.human.payload?.note?"（"+acc.human.payload.note+"）":""}`));
  }
  return card;
}

// ---------- add project
$("pick").onclick = async () => { try { const d=await api("/api/pick-folder",{}); if(d.path){ $("npath").value=d.path;
  if(!$("nid").value) $("nid").value=d.path.split("/").pop().toLowerCase().replace(/[^a-z0-9._-]+/g,"-"); } } catch(e){ toast(e.message); } };
$("add").onclick = async () => {
  const job = await start("project_add",{path:$("npath").value.trim(), id:$("nid").value.trim(), branch:$("nbranch").value.trim()||"main"});
  if(job){ current=$("nid").value.trim(); localStorage.setItem("aidt.project",current); $("npath").value=""; $("nid").value=""; }
};

// ---------- jobs
async function start(kind, args={}){
  try { const j = await api("/api/jobs",{kind,args}); selectJob(j.id); await loadJobs(); return j; }
  catch(e){ toast(e.message); return null; }
}
function errRow(r){
  return el("div",{class:"err-row"+(r.warn?" warn":"")},
    el("div",{class:"err-row-head"},
      el("span",{class:"err-code"},r.code),
      r.proj ? el("span",{class:"err-proj"},r.proj) : ""),
    el("div",{class:"err-msg"},r.label),
    r.detail ? el("details",{"data-det-key":"err:"+r.label},
      el("summary",{},"查看详情"), el("pre",{},r.detail)) : "");
}
async function loadErrors(){
  let d; try { d = await api("/api/errors"); } catch(e){ return; }
  const rows=[...(d.failed_jobs||[]).map(j=>({
      run: j.id || "",
      code: j.error?.code || "JOB_FAIL",
      warn: false,
      proj: j.project || "",
      label:`${j.label} 失败（退出码 ${j.exit_code}）`,
      detail:(j.error?.hint?j.error.hint+"\n\n":"")+(j.tail||[]).join("\n")})),
    ...(d.errors||[]).map(e=>({
      run: e.run_id || "",
      code: e.level || "ERROR",
      warn: e.level === "WARN" || e.level === "WARNING",
      proj: e.logger || "",
      label: e.message,
      detail:e.run_id?"运行 "+e.run_id:""}))];
  $("errCard").hidden = !rows.length;
  const box=$("errList");
  const openErr = saveOpenDetails(box);
  box.innerHTML="";
  // Group by run: the newest run stays expanded, older runs collapse into a
  // <details> so the card shows what just failed without burying history.
  const groups=[]; const byRun=new Map();
  for(const r of rows.slice(0,20)){
    if(!byRun.has(r.run)){ const g=[]; byRun.set(r.run,g); groups.push([r.run,g]); }
    byRun.get(r.run).push(r);
  }
  groups.forEach(([run, rs], i)=>{
    const head=[el("span",{class:"err-run-dot"}),
      el("span",{class:"mono"}, run ? "运行 "+run : "未关联运行"),
      el("span",{},` · ${rs.length} 条`)];
    if(i===0){
      box.append(el("div",{class:"err-run-head"}, ...head));
      rs.forEach(r=>box.append(errRow(r)));
    } else {
      const det=el("details",{class:"err-group","data-det-key":"errgrp:"+(run||"none")},
        el("summary",{}, ...head));
      rs.forEach(r=>det.append(errRow(r)));
      box.append(det);
    }
  });
  restoreOpenDetails(box, openErr);
}
function dayLabel(ts){
  const d=new Date(ts*1000), now=new Date();
  const same=(a,b)=>a.getFullYear()===b.getFullYear()&&a.getMonth()===b.getMonth()&&a.getDate()===b.getDate();
  if(same(d,now)) return "今天";
  const y=new Date(now); y.setDate(now.getDate()-1);
  if(same(d,y)) return "昨天";
  return d.toLocaleDateString();
}
async function loadJobs(){
  lastOvAt = Date.now();
  try { jobsCache = (await api("/api/jobs")).jobs; markNet(true); } catch(e){ markNet(false); return; }
  const box=$("jobs"); box.innerHTML="";
  renderAll();
  loadErrors();
  if(!jobsCache.length) box.append(el("div",{class:"empty"},"还没有操作。"));
  let lastDay="";
  for(const j of jobsCache){
    const dl=dayLabel(j.started);
    if(dl!==lastDay){ lastDay=dl; box.append(el("div",{class:"job-day"},dl)); }
    const t=new Date(j.started*1000).toLocaleTimeString();
    box.append(el("div",{class:"job"+(j.id===jobId?" on":""),onclick:()=>selectJob(j.id)},
      el("span",{class:"dot "+j.status}), el("span",{},`${j.label}${j.project?" · "+j.project:""}`),
      el("span",{class:"spacer"}), el("span",{class:"empty"},`${JOBST[j.status]} ${t}`)));
  }
  if(jobId === null && jobsCache.length){ jobId = jobsCache[0].id; openJobId = jobId; pollLog(); }
  renderLogBlocks();
}
const jobBuf = new Map();  // job id -> {lines: [], next: 0}
let openJobId = null;
function bufFor(id){ let b = jobBuf.get(id); if(!b){ b = {lines: [], next: 0}; jobBuf.set(id, b); } return b; }
function renderLogBlocks(){
  const box = $("logBlocks"); if(!box) return;
  const openPre = box.querySelector(".logblock.open pre");
  const keepScroll = openPre ? {top: openPre.scrollTop,
    atBottom: openPre.scrollTop + openPre.clientHeight >= openPre.scrollHeight - 30} : null;
  box.innerHTML = "";
  if(!jobsCache.length){ box.append(el("div",{class:"hint"},"还没有操作。")); return; }
  for(const j of jobsCache.slice(0, 10)){
    const buf = bufFor(j.id), open = j.id === openJobId;
    const head = el("div",{class:"lb-head"},
      el("span",{class:"dot "+j.status}),
      el("span",{class:"lb-label"}, j.label),
      j.project ? el("span",{class:"lb-meta"}, j.project) : "",
      el("span",{class:"lb-meta"}, JOBST[j.status] || j.status),
      el("span",{class:"lb-meta"}, new Date(j.started*1000).toLocaleTimeString("zh-CN",{hour12:false})),
      el("span",{class:"lb-lines"}, buf.lines.length ? buf.lines.length + " 行" : ""),
      el("span",{class:"lb-meta"}, open ? "▾" : "▸"));
    head.onclick = () => { if(openJobId === j.id){ openJobId = null; renderLogBlocks(); } else selectJob(j.id); };
    const block = el("div",{class:"logblock"+(open?" open":"")}, head);
    if(open){
      const pre = el("pre",{}, buf.lines.length ? buf.lines.join("\n") + "\n" : "（暂无输出）");
      pre.dataset.job = j.id;
      block.append(pre);
    }
    box.append(block);
  }
  if(keepScroll){ const pre = box.querySelector(".logblock.open pre");
    if(pre) pre.scrollTop = keepScroll.atBottom ? pre.scrollHeight : keepScroll.top; }
}
function selectJob(id){ jobId=id; openJobId=id; pollLog(); loadJobs();
  document.querySelector('.records-tabs button[data-rtab="log"]')?.click(); }
async function pollLog(){
  if(!jobId) return;
  const buf = bufFor(jobId);
  let j; try { j = await api(`/api/jobs/${jobId}?since=${buf.next}`); } catch(e){ return; }
  if(j.lines.length){ buf.lines.push(...j.lines); if(buf.lines.length > 2000) buf.lines.splice(0, buf.lines.length - 2000);
    const pre = document.querySelector(`.logblock.open pre[data-job="${jobId}"]`);
    if(pre){ const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
      pre.textContent = buf.lines.join("\n") + "\n"; if(atBottom) pre.scrollTop = pre.scrollHeight; }
    const cnt = document.querySelector(".logblock.open .lb-lines"); if(cnt) cnt.textContent = buf.lines.length + " 行"; }
  buf.next = j.next; since = j.next;
  $("logTitle").textContent = `${j.label}${j.project?" · "+j.project:""} — ${JOBST[j.status]}${j.exit_code!=null&&j.status==="failed"?" (退出码 "+j.exit_code+")":""}`;
  const stPill = $("logStatus");
  if(stPill){ stPill.hidden = false; stPill.className = "pill" + (j.status==="failed"?" warn":""); stPill.textContent = JOBST[j.status] || j.status; }
  if(j.error){
    const hint = `${j.error.code} · ${j.error.hint}`;
    $("logTitle").textContent += " — " + hint;
    $("logTitle").title = hint;
  }
  $("stop").disabled = j.status!=="running";
  $("stop").onclick = async () => { if(confirm("停止这个操作？进行中的任务会在恢复后重新排队。")) { await api(`/api/jobs/${jobId}/stop`,{}); toast("正在停止…"); } };
  if(j.status!=="running" && !finishedSeen.has(j.id)){ finishedSeen.add(j.id); refresh(); }
}

// ---------- quit
function askQuit(running, labels=[]){
  return new Promise(resolve => {
    const mask=$("quitMask"), ok=$("quitConfirm"), cancel=$("quitCancel");
    const detail = labels.length ? `（${labels.join("、")}）` : "";
    $("quitText").textContent = `还有 ${running} 个操作正在运行${detail}。内部的经理、架构师、开发或审核角色可能仍在工作，退出会立即停止它们。确定关闭吗？`;
    mask.hidden = false;
    const finish = (v) => {
      mask.hidden = true;
      ok.onclick = null; cancel.onclick = null;
      release();
      resolve(v);
    };
    const release = trapFocus(mask, () => finish(false));
    ok.onclick = () => finish(true);
    cancel.onclick = () => finish(false);
  });
}

$("quit").onclick = async () => {
  const runningJobs = (jobsCache || []).filter(j => j.status === "running");
  if(runningJobs.length){
    if(!await askQuit(runningJobs.length, runningJobs.map(j => j.label).filter(Boolean))) return;
    try { await api("/api/shutdown", {force:true}); }
    catch(e){ toast(e.message); return; }
  } else {
    try { await api("/api/shutdown", {}); }
    catch(e){
      if(e.status === 409){
        if(!await askQuit(e.data.running)) return;
        try { await api("/api/shutdown", {force:true}); }
        catch(e2){ toast(e2.message); return; }
      } else { toast(e.message); return; }
    }
  }
  document.body.replaceChildren();
};


// ---------- 团队协作 (live team view, /api/flow)
const EDGE_COLOR = {"manager>architect":"#8e44ef","architect>developer":"#2f5bea","developer>reviewer":"#f2a100",
  "reviewer>developer":"#c62828","reviewer>manager":"#1f8a4c"};
let flowData = null;
function flowSecs(s){ return s==null ? "" : s<60 ? `${s} 秒` : `${Math.floor(s/60)} 分 ${s%60} 秒`; }
function fmtUsd(v){ if(v==null) return ""; return "$"+(v>=1 ? v.toFixed(2) : v>=0.01 ? v.toFixed(3) : v.toFixed(4)); }
function relAgo(iso){
  if(!iso) return "";
  const s = Math.max(0, (Date.now() - new Date(iso)) / 1000);
  if(s < 45) return "刚刚";
  if(s < 3600) return `${Math.max(1, Math.floor(s/60))} 分钟前`;
  if(s < 86400) return `${Math.floor(s/3600)} 小时前`;
  return new Date(iso).toLocaleDateString("zh-CN",{month:"numeric", day:"numeric"});
}
function shortModel(m){ return (m||"").replace(/^openrouter\//,""); }
function paintLastDone(box, info){
  const ld = box.querySelector(".lastdone");
  if(!ld) return;
  const done = info.last_done;
  if(done && !info.thinking){
    const when = new Date(done.finished_at).toLocaleTimeString("zh-CN",{hour12:false, hour:"2-digit", minute:"2-digit"});
    const what = done.task_title || (done.task_id ? "任务 " + done.task_id.split(":").pop() : "");
    const dur = done.duration_ms != null ? flowSecs(Math.round(done.duration_ms/1000)) : "";
    ld.textContent = `上次 ${when}${what ? " · " + what : ""}${dur ? " · 用时 " + dur : ""}`;
    ld.title = ld.textContent;
  } else { ld.textContent = ""; ld.title = ""; }
}
function bindMetaActions(box, info){
  const t = box.querySelector(".task");
  if(t){
    const tid = info.thinking ? info.task_id : info.last_done?.task_id;
    t.dataset.tid = tid || ""; t.style.cursor = tid ? "copy" : "";
    if(!t.dataset.bound){ t.dataset.bound = "1";
      t.addEventListener("click", e=>{ e.stopPropagation(); const id = t.dataset.tid;
        if(id){ navigator.clipboard?.writeText(id).catch(()=>{}); toast("已复制任务 ID"); } }); }
  }
  const m = box.querySelector(".model");
  if(m && !m.dataset.bound){ m.dataset.bound = "1";
    m.addEventListener("click", e=>{ e.stopPropagation(); m.classList.toggle("expanded"); }); }
}
const prevAgentState = new Map();
function flashOnChange(box, key, state){
  const prev = prevAgentState.get(key);
  prevAgentState.set(key, state);
  if(prev === undefined || prev === state) return;
  const cls = state === "done" && prev === "run" ? "flash-done" : state === "run" ? "flash-run" : "";
  if(!cls) return;
  box.classList.remove("flash-done", "flash-run"); void box.offsetWidth;
  box.classList.add(cls);
  setTimeout(()=>box.classList.remove(cls), 1700);
}
function renderAgents(d){
  for(const r of ["manager","architect","reviewer"]){
    const info = d.roles[r] || {}, box = $("ag-"+r);
    if(!box) continue;
    flashOnChange(box, r, info.thinking ? "run" : info.last_done ? "done" : "idle");
    box.classList.toggle("thinking", !!info.thinking);
    box.classList.toggle("blocked", false);
    box.classList.toggle("done", !info.thinking && !!info.last_done);
    const state = info.thinking ? `思考中 ${flowSecs(info.elapsed_s)}`
      : info.last_done ? (info.last_done.status === "OK" ? "已完成" : "上次未成功")
      : "尚未开始";
    const st = box.querySelector(".state"); st.textContent = state; st.title = state;
    const m = box.querySelector(".model");
    if(m){ m.textContent = shortModel(info.model || ""); m.title = info.model || ""; }
    const t = box.querySelector(".task");
    t.textContent = info.thinking ? (info.activity || info.task_title || (info.task_id ? "任务 " + info.task_id : (r==="manager"||r==="architect" ? "规划 / 验收" : "进行中"))) : "当前没有任务";
    t.title = t.textContent;
    paintLastDone(box, info);
    bindMetaActions(box, info);
  }
  renderDevelopers(d);
}
let devSig = "";
function renderDevelopers(d){
  const col = $("devCol"); if(!col) return;
  let roster = d.developers || [];
  if(!roster.length){  // older payload: fall back to the aggregate developer role
    const info = (d.roles || {}).developer || {};
    roster = [{id:"developer", name:"", model:info.model, executor:"",
               thinking:info.thinking, task_id:info.task_id, task_title:info.task_title,
               elapsed_s:info.elapsed_s, last_done:info.last_done}];
  }
  const sig = roster.map(x=>x.id).join(",");
  if(sig !== devSig){
    devSig = sig;
    col.replaceChildren(...roster.map(dev => {
      const box = el("div",{class:"agent dev", id:"ag-"+dev.id});
      box.append(el("div",{class:"body"},
        el("div",{class:"name"}), el("div",{class:"state"}),
        el("div",{class:"meta mono model"}), el("div",{class:"meta task"}),
        el("div",{class:"meta lastdone"})));
      return box;
    }));
  }
  for(const dev of roster){
    const box = $("ag-"+dev.id); if(!box) continue;
    flashOnChange(box, dev.id, dev.thinking ? "run" : dev.last_done ? "done" : "idle");
    box.classList.toggle("thinking", !!dev.thinking);
    box.classList.toggle("done", !dev.thinking && !!dev.last_done);
    const name = box.querySelector(".name");
    name.replaceChildren(roleIcon("developer"), document.createTextNode(dev.name || dev.id),
      el("small",{},"Developer"),
      ...(dev.name ? [el("span",{class:"devid"}, dev.id)] : []));
    name.title = dev.id;
    const st = box.querySelector(".state");
    const state = dev.thinking ? `执行中 ${flowSecs(dev.elapsed_s)}`
      : dev.last_done ? (dev.last_done.status === "OK" ? "已完成" : "上次未成功") : "尚未开始";
    st.textContent = state; st.title = state;
    const m = box.querySelector(".model");
    m.textContent = shortModel(dev.model || "") + (dev.executor && dev.executor !== "llm" ? " · " + dev.executor : "");
    m.title = (dev.model || "") + (dev.provider ? " · " + dev.provider : "");
    const t = box.querySelector(".task");
    t.textContent = dev.thinking ? (dev.task_title || (dev.task_id ? "任务 " + dev.task_id : "进行中")) : "当前没有任务";
    t.title = t.textContent;
    paintLastDone(box, dev);
    bindMetaActions(box, dev);
  }
}
// Line geometry between two boxes. kind: "fwd" (flow direction), "back"
// (reviewer -> developer: the bottom-most Developer is routed along the
// bottom; any Developer above it is reached through the gap between its own
// card and the card below, so the line never sweeps across a sibling card),
// "return" (reviewer -> manager, routed along the top). Handles the wide
// 4-column layout and the narrow 2x2 fallback, including the stacked
// Developer column.
function edgeGeom(fromId, toId, kind, flow, nextId){
  const fr = flow.getBoundingClientRect();
  const R = id => { const b = $(id).getBoundingClientRect();
    return {l:b.left-fr.left, r:b.right-fr.left, t:b.top-fr.top, b:b.bottom-fr.top,
            cx:(b.left+b.right)/2-fr.left, cy:(b.top+b.bottom)/2-fr.top}; };
  const a = R(fromId), z = R(toId), pad = 5;
  const wide = Math.abs(R("ag-manager").cy - R("ag-reviewer").cy) < 20;
  if(kind === "back"){
    if(nextId){  // a sibling card sits below: thread the inter-card gap
      const nz = R(nextId), yc = (z.b + nz.t) / 2, x2 = z.cx + 10;
      return {d:`M${a.l-pad},${yc} L${x2},${yc} L${x2},${z.b+2}`,
              lx:(a.l + x2)/2, ly:yc-6, anchor:"middle"};
    }
    const y = Math.max(a.b, z.b) + 22, x1 = a.cx - 10, x2 = z.cx + 10;
    return {d:`M${x1},${a.b+2} Q${(x1+x2)/2},${y} ${x2},${z.b+2}`, lx:(x1+x2)/2, ly:y+2, anchor:"middle"};
  }
  if(kind === "return"){
    if(wide){
      const y = Math.min(a.t, z.t) - 22;
      return {d:`M${a.cx},${a.t-2} Q${(a.cx+z.cx)/2},${y} ${z.cx},${z.t-2}`, lx:(a.cx+z.cx)/2, ly:y+4, anchor:"middle"};
    }
    const midY = (a.t + z.b) / 2;
    return {d:`M${a.cx},${a.t-pad} L${a.cx},${midY} L${z.cx},${midY} L${z.cx},${z.b+pad}`,
            lx:z.cx+10, ly:midY+4, anchor:"start", hideNarrow:true};
  }
  if(Math.abs(a.cy - z.cy) < 24)
    return {d:`M${a.r+pad},${a.cy} L${z.l-pad},${z.cy}`, lx:(a.r+z.l)/2, ly:a.cy-8, anchor:"middle"};
  if(Math.abs(a.cx - z.cx) < 30)
    return {d:`M${a.cx},${a.b+pad} L${z.cx},${z.t-pad}`, lx:a.cx-10, ly:(a.b+z.t)/2+4, anchor:"end", hideNarrow:true};
  if(wide || z.l >= a.r - 4){
    const midX = (a.r + z.l) / 2;
    return {d:`M${a.r+pad},${a.cy} L${midX},${a.cy} L${midX},${z.cy} L${z.l-pad},${z.cy}`,
            lx:midX, ly:Math.min(a.cy, z.cy)-8, anchor:"middle"};
  }
  const midY = (a.b + z.t) / 2;
  return {d:`M${a.cx},${a.b+pad} L${a.cx},${midY} L${z.cx},${midY} L${z.cx},${z.t-pad}`,
          lx:a.cx-10, ly:midY+4, anchor:"end", hideNarrow:true};
}
function renderEdges(d){
  const flow = $("flow"), g = $("flowEdges"), defs = $("flowSvg").querySelector("defs");
  if(!flow.offsetWidth) return;  // tab hidden
  g.innerHTML = ""; defs.innerHTML = "";
  const NS = "http://www.w3.org/2000/svg";
  const mk = (tag, attrs) => { const e=document.createElementNS(NS, tag); for(const [k,v] of Object.entries(attrs)) e.setAttribute(k,v); return e; };
  const devs = (d.developers && d.developers.length) ? d.developers : [{id:"developer", thinking:false}];
  const elId = role => role === "developer" ? null : "ag-"+role;
  for(const e of d.edges){
    const rk = e.from+">"+e.to;
    const kind = rk === "reviewer>developer" ? "back" : rk === "reviewer>manager" ? "return" : "fwd";
    let pairs;
    if(e.from === "developer") pairs = devs.map(x => ["ag-"+x.id, elId(e.to), x, null]);
    else if(e.to === "developer") pairs = devs.map((x, i) => [elId(e.from), "ag-"+x.id, x,
      i + 1 < devs.length ? "ag-"+devs[i+1].id : null]);
    else pairs = [[elId(e.from), elId(e.to), null, null]];
    let labelled = false;
    for(const [fid, tid, dev, nextId] of pairs){
      if(!$(fid) || !$(tid)) continue;
      let active = e.active;
      if(dev && e.to === "developer" && dev.thinking) active = true;
      const geo = edgeGeom(fid, tid, kind, flow, nextId); if(!geo) continue;
      const color = active ? (EDGE_COLOR[rk]||"#2f5bea") : "var(--edge-idle)";
      const mid = "arrow-"+fid+"-"+tid;
      const marker = mk("marker",{id:mid, viewBox:"0 0 10 10", refX:"6", refY:"5", markerWidth:"3.2", markerHeight:"3.2", orient:"auto-start-reverse"});
      marker.append(mk("path",{d:"M0,0 L10,5 L0,10 z", fill:color})); defs.append(marker);
      const line = mk("path",{d:geo.d, class:"edge"+(active?" on":""), "marker-end":`url(#${mid})`, "data-edge":rk});
      line.style.stroke = color;
      const title = mk("title",{}); title.textContent = `${e.label}${e.last_at?" · 上次 "+new Date(e.last_at).toLocaleTimeString():""}`; line.append(title);
      g.append(line);
      if(labelled) continue;
      if(geo.hideNarrow && flow.offsetWidth < 320) continue;
      labelled = true;
      const txt = mk("text",{x:geo.lx, y:geo.ly, "text-anchor":geo.anchor, class:"elabel"+(e.active?" on":"")});
      if(e.active) txt.style.fill = EDGE_COLOR[rk]||"#2f5bea";
      txt.textContent = e.label;
      if(!e.active && e.last_at){  // keep the last handoff time visible after the glow fades
        const ts = mk("tspan",{class:"etime", dx:"4"});
        ts.textContent = relAgo(e.last_at);
        txt.append(ts);
      }
      g.append(txt);
    }
  }
}
function renderFlow(d){ if(!d) return; flowData = d; $("flowLoad")?.remove(); renderAgents(d); renderEdges(d); syncInspector(false); updateTopStat();
  const fc=$("flowCost");
  if(fc){ const cst=d.cost;
    fc.textContent = cst && cst.calls ? `累计估算 ${fmtUsd(cst.usd)} · 令牌 ${((cst.input_tokens||0)+(cst.output_tokens||0)).toLocaleString("en-US")}` : "";
    fc.title = "按价格表（设置→模型价格）把全部调用令牌折算的估算值；走免费额度时实际不花钱。未定价模型的调用只计令牌、不计金额。";
  } }

// ---------- flow node inspector: click a card, see its recent model calls
let inspectKey=null, inspectSig="";
function agentInfo(key){
  if(!flowData) return null;
  if(flowData.roles && flowData.roles[key]) return {info:flowData.roles[key], role:key, name:""};
  const dev=(flowData.developers||[]).find(d=>d.id===key);
  if(dev) return {info:dev, role:"developer", name:dev.name||""};
  return null;
}
function openInspector(key){ inspectKey=key; inspectSig=""; $("inspectorCard").hidden=false; syncInspector(true); }
function closeInspector(){
  inspectKey=null; $("inspectorCard").hidden=true;
  document.querySelectorAll("#flow .agent.sel").forEach(b=>b.classList.remove("sel"));
}
function syncInspector(force){
  if(!inspectKey) return;
  const found=agentInfo(inspectKey); if(!found) return;
  const {info, role, name}=found;
  const sig=[info.thinking?"1":"0", info.task_id||"", info.last_done?.task_id||"", info.last_done?.status||""].join("|");
  document.querySelectorAll("#flow .agent").forEach(b=>b.classList.toggle("sel", b.id==="ag-"+inspectKey));
  if(!force && sig===inspectSig) return;
  inspectSig=sig;
  const dispName = role==="developer" ? (name||inspectKey) : (AIDT.label("role",role).split(" ")[0]||role);
  const head=$("inspHead"); head.innerHTML="";
  head.append(roleIcon(role), el("b",{},dispName),
    el("span",{class:"hint"},role==="developer"?("Developer · "+inspectKey):role),
    el("button",{class:"btn btn-sm x",onclick:closeInspector},"关闭"));
  const body=$("inspBody"); body.innerHTML="";
  const state = info.thinking ? `执行中 ${flowSecs(info.elapsed_s||0)}`
    : info.last_done ? (info.last_done.status==="OK" ? "已完成" : "上次未成功") : "尚未开始";
  const meta=el("div",{class:"insp-meta"});
  meta.append(el("div",{},"状态："+state));
  if(info.model) meta.append(el("div",{},"模型：",el("span",{class:"mono"},info.model+(info.executor&&info.executor!=="llm"?" · "+info.executor:""))));
  if(info.thinking && (info.task_title||info.task_id)) meta.append(el("div",{},"当前任务："+(info.task_title||info.task_id)));
  if(info.last_done){ const dn=info.last_done;
    meta.append(el("div",{},"上次任务："+(dn.task_title||dn.task_id||"")+(dn.duration_ms!=null?` · 用时 ${flowSecs(Math.round(dn.duration_ms/1000))}`:""))); }
  const tid = info.thinking ? info.task_id : info.last_done?.task_id;
  if(tid) meta.append(el("div",{},el("button",{class:"btn btn-sm",onclick:()=>openTaskOnBoard(tid)},"在看板查看此任务")));
  body.append(meta);
  const listBox=el("div",{});
  body.append(el("h4",{style:"margin:4px 0 6px;font-size:var(--text-base)"},"最近调用（点击展开全文）"), listBox);
  loadCalls(inspectKey, listBox);
}
async function loadCalls(key, box){
  box.innerHTML=""; box.append(el("div",{class:"hint"},"加载中…"));
  try{
    const d=await api("/api/calls?project="+encodeURIComponent(current||""));
    const rows=(d.calls||[]).filter(c=>c.role===key).slice(0,8);
    box.innerHTML="";
    if(!rows.length){ box.append(el("div",{class:"hint"},"暂无调用记录")); return; }
    for(const c of rows) box.append(callRow(c));
  }catch(e){ box.innerHTML=""; box.append(el("div",{class:"hint"},"调用记录加载失败")); }
}
function callRow(c){
  const stCls = c.status==="OK" ? "st-ok" : (c.status==="RUNNING" ? "st-run" : ((c.status==="ERROR"||c.status==="FAILED") ? "st-err" : ""));
  const dur = c.duration_ms!=null ? flowSecs(Math.round(c.duration_ms/1000)) : (c.elapsed_s!=null ? flowSecs(c.elapsed_s)+"…" : "");
  const row=el("div",{class:"callrow"},
    el("div",{class:"r1"},
      el("span",{class:"tm"},(c.created_at||"").slice(11,19)),
      el("span",{class:"md mono"},c.model||c.kind||""),
      el("span",{class:stCls},c.status||""),
      el("span",{class:"tm"},dur),
      el("span",{class:"tm"},`in ${c.input_tokens||0} / out ${c.output_tokens||0}`),
      c.cost_usd!=null ? el("span",{class:"tm"},fmtUsd(c.cost_usd)) : ""),
    c.output_preview ? el("div",{class:"pv"},c.output_preview) : "");
  let open=false, det=null;
  row.addEventListener("click",async()=>{
    if(open){ det?.remove(); det=null; open=false; return; }
    open=true; det=el("div",{class:"hint"},"加载全文…"); row.append(det);
    try{
      const full=await api("/api/calls/"+c.id);
      det.remove();
      const cut=t=>{ t=t||""; return t.length>5000 ? t.slice(0,5000)+"\n…（已截断）" : t; };
      det=el("div",{},
        el("div",{class:"hint",style:"margin-top:6px"},"输入"), el("pre",{class:"calltext"},cut(full.input_text)),
        el("div",{class:"hint"},"输出"), el("pre",{class:"calltext"},cut(full.output_text)));
      row.append(det);
    }catch(e){ det.textContent="全文加载失败"; }
  });
  return row;
}
for(const r of ["manager","architect","reviewer"]) $("ag-"+r)?.addEventListener("click",()=>openInspector(r));
$("devCol")?.addEventListener("click",e=>{ const b=e.target.closest(".agent"); if(b) openInspector(b.id.slice(3)); });
let flowBusy = false;
async function pollFlow(){
  if(document.visibilityState!=="visible" || !$("runView").classList.contains("on") || flowBusy) return;
  flowBusy = true;
  try { const d = await api("/api/flow"+(current?`?project=${encodeURIComponent(current)}`:""));
    flowError = ""; markNet(true); renderFlow(d); }
  catch(e){ flowError = e.message || "读取失败"; markNet(false); }
  finally { flowBusy = false; }
  const st = $("flowStale"); if(st) st.hidden = !flowError;
}
window.addEventListener("resize", ()=>flowData && renderEdges(flowData));
document.addEventListener("visibilitychange", ()=>{ if(document.visibilityState==="visible"){ refresh(); loadJobs(); pollFlow(); }});

let sseOpen = false;
function syncBoardProject(){
  const f=$("boardFrame");
  if(f && f.src) f.contentWindow?.postMessage({type:"aidt-project", project:current}, location.origin);
}
function openTaskOnBoard(taskId){
  const f=$("boardFrame"), q="token="+encodeURIComponent(TOKEN)+"&embed=1";
  const fresh=!f.src;
  if(fresh) f.src="/dashboard?"+q+(current?"&project="+encodeURIComponent(current):"");
  showTab("board");
  setTimeout(()=>f.contentWindow?.postMessage({type:"aidt-task", project:current, task:taskId}, location.origin), fresh?600:80);
}
function notifyFrames(){
  for(const id of ["boardFrame","settingsFrame"]){
    const f=$(id);
    if(f && f.src) f.contentWindow?.postMessage({type:"aidt-change"}, location.origin);
  }
}
function connectEvents(){
  if(!window.EventSource) return;
  const t=new URLSearchParams(location.search).get("token")||"";
  const es=new EventSource("/api/events/stream?token="+encodeURIComponent(t));
  es.onopen = ()=>{ sseOpen = true; };
  es.onerror = ()=>{ sseOpen = false; };
  let timer=null;
  es.addEventListener("change",()=>{
    if(timer) return;
    timer=setTimeout(()=>{ timer=null; if(document.visibilityState==="visible"){
      refresh(); loadJobs(); pollFlow(); notifyFrames();
    }},250);
  });
}
const ROLE_ICONS = {
  manager: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 22V3"/><path d="M4 4c4-2 8 2 12 0v9c-4 2-8-2-12 0"/></svg>',
  architect: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="2"/><path d="M11 7 5 21M13 7l6 14M8.6 14h6.8"/></svg>',
  developer: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m8 7-5 5 5 5M16 7l5 5-5 5"/></svg>',
  reviewer: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m8.5 12.2 2.4 2.4 4.6-5"/></svg>',
};
function roleIcon(role){
  const s = el("span",{class:"role-ic "+role});
  s.innerHTML = ROLE_ICONS[role] || "";
  return s;
}
for(const el2 of document.querySelectorAll(".agent .name[data-role]")){
  const r=el2.dataset.role, [zh,en]=AIDT.label("role",r).split(" ");
  el2.textContent=""; el2.append(roleIcon(r), zh+" "); el2.append(el("small",{},en||""));
}
for(const btn of document.querySelectorAll(".records-tabs button[data-rtab]")){
  btn.onclick = () => {
    const k = btn.dataset.rtab;
    for(const b of document.querySelectorAll(".records-tabs button[data-rtab]")){
      const on = b.dataset.rtab === k;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", String(on));
    }
    for(const p of document.querySelectorAll(".rtab-pane")){
      p.hidden = p.id !== "pane-"+k;
    }
  };
}
const dispMenu = $("dispMenu");
if(dispMenu){
  document.addEventListener("click", e=>{ if(dispMenu.open && !dispMenu.contains(e.target)) dispMenu.open = false; });
  dispMenu.querySelectorAll("select").forEach(s=>s.addEventListener("change", ()=>{ dispMenu.open = false; }));
}
if($("copyLog")) $("copyLog").onclick = async () => {
  const id = openJobId || jobId, buf = id ? jobBuf.get(id) : null;
  const txt = buf ? buf.lines.join("\n") : "";
  if(!txt){ toast("先展开一个操作块"); return; }
  try { await navigator.clipboard.writeText(txt); toast("已复制日志"); }
  catch(e){ toast("复制失败"); }
};
connectEvents();
refresh(); loadJobs();
pollFlow();
// Poll independently of SSE/jobs: a plan can finish while a real run is still
// starting, and a CLI-driven run never appears in jobsCache. Stopping here left
// the team view frozen on "空闲" even though work continued.
setInterval(pollFlow, 1500);
setInterval(()=>{
  if(document.visibilityState!=="visible") return;
  const now = Date.now();
  if(now - lastOvAt >= (sseOpen ? 30000 : 4000)){ refresh(); loadJobs(); }
  const j=jobsCache.find(x=>x.id===jobId);
  if(jobId && (!j || j.status==="running")) pollLog();
}, 1000);

// ---------- 项目总览 summary card (data: /api/overview + /api/flow + /api/jobs + /api/errors)
// Reorganises the existing project information: repo path + default branch, real task
// counts, the four-role state, configuration problems and the latest run / error. The
// four-role flow diagram (团队协作) and the ①…④ business controls stay untouched, and
// 运行历史 stays a secondary entry: it reads /api/jobs, exactly like this card.
let flowError = "", errorsState = {loaded:false, count:0, msg:""}, ovJobs = [];
const OV_ROLES = ["manager","architect","developer","reviewer"];
function setPill(id, cls, text){
  const b = $(id); if(!b) return;
  b.className = "pill mini-pill" + (cls ? " " + cls : "");
  b.textContent = text;
}
function roleChip(role, info, blocked){
  const name = (L("role", role) || role).split(" ")[0];
  let cls = "ov-chip", txt = "空闲";
  if(info.thinking){ cls += " think"; txt = "执行中 " + flowSecs(info.elapsed_s); }
  else if(blocked){ cls += " blocked"; txt = "阻塞"; }
  else if(info.last_done){ cls += " done"; txt = "已完成"; }
  const chip = el("span",{class:cls,"data-role":role}, name + "·" + txt);
  chip.title = info.thinking ? (info.task_title || info.task_id || "进行中") : (info.model || "");
  return chip;
}
function updateTopStat(){
  const t=$("topStat"); if(!t) return;
  let n=0;
  if(flowData){ for(const info of Object.values(flowData.roles||{})) if(info.thinking) n++;
    for(const d of flowData.developers||[]) if(d.thinking) n++; }
  t.innerHTML="";
  t.className="topstat"+(n?" run":"");
  t.append(el("span",{class:"dot"}), document.createTextNode(n?`执行中 ${n}`:"空闲"));
  if(errorsState.loaded && errorsState.count>0) t.append(el("span",{class:"errn"},`错误 ${errorsState.count}`));
  updateStatusBar();
}
/* One-glance status bar under the top bar: current project, overall state,
   running count, pending-approval button and the cost estimate. Everything on
   it is derived from the same data the top stat and overview already load. */
function updateStatusBar(){
  const bar = $("statusBar"); if(!bar) return;
  const proj = (ov.projects||[]).find(x=>x.id===current);
  $("sbProj").textContent = proj ? (proj.name || proj.id) : "未选择项目";
  let n=0;
  if(flowData){ for(const info of Object.values(flowData.roles||{})) if(info.thinking) n++;
    for(const d of flowData.developers||[]) if(d.thinking) n++; }
  const counts = (proj && proj.counts) || {};
  const blocked = ((counts.BLOCKED||0) + (counts.FAILED||0)) > 0;
  $("sbDot").className = "dot" + (blocked ? " sb-err" : n ? " sb-run" : "");
  $("sbState").textContent = blocked ? "有阻塞" : n ? "执行中" : "空闲";
  $("sbRun").textContent = `运行中 ${n}`;
  const slot = $("sbPending"); slot.innerHTML = "";
  const pending = (ov.projects||[]).filter(p=>{ const a=p.acceptance||{};
    return (a.status==="AWAITING_HUMAN" || a.status==="GAPS") && !a.stale; });
  if(pending.length){
    const b = el("button",{class:"btn btn-sm warn-btn"},`待你处理 ${pending.length}`);
    b.title = "有项目在等你验收";
    b.onclick = ()=>{ const pid = pending[0].id;
      if(pid !== current){ current = pid; localStorage.setItem("aidt.project", pid); renderAll(true); syncBoardProject(); }
      showTab("run");
      setTimeout(()=>$("acceptCard")?.scrollIntoView({behavior:"smooth", block:"start"}), 80); };
    slot.append(b);
  }
  const errEl = $("sbErr");
  if(errorsState.loaded && errorsState.count>0){ errEl.hidden = false; errEl.textContent = `错误 ${errorsState.count}`; }
  else errEl.hidden = true;
  const cst = flowData && flowData.cost;
  $("sbCost").textContent = cst && cst.calls
    ? `估算 ${fmtUsd(cst.usd)} · 令牌 ${((cst.input_tokens||0)+(cst.output_tokens||0)).toLocaleString("en-US")}` : "";
}
function renderFlowOverview(){
  updateTopStat();
  const box = $("ovFlow"); if(!box) return;
  box.innerHTML = "";
  if(flowError && !flowData){
    setPill("ovFlowState","err","读取失败");
    box.append(el("div",{class:"ov-empty err"},"/api/flow 读取失败：" + flowError));
    return;
  }
  if(!flowData){
    setPill("ovFlowState","","加载中…");
    box.append(el("div",{class:"ov-empty"},"正在读取 /api/flow…"));
    return;
  }
  setPill("ovFlowState","ok","实时");
  const proj = (ov.projects || []).find(x=>x.id===current);
  const blocked = ((proj?.counts?.BLOCKED||0) + (proj?.counts?.FAILED||0)) > 0;
  const roles = flowData.roles || {};
  const row = el("div",{class:"ov-state"});
  for(const r of OV_ROLES) row.append(roleChip(r, roles[r] || {}, blocked));
  box.append(row);
  // empty state: all four roles exist but nobody has called a model yet
  if(!OV_ROLES.some(r=>roles[r]?.thinking || roles[r]?.last_done))
    box.append(el("div",{class:"ov-empty"}, flowData.note || "四个角色都还没有调用记录（空闲）。"));
}
function renderOverview(){
  const box = $("ovBody"); if(!box) return;
  box.innerHTML = "";
  if(!ovLoaded){
    setPill("ovState","","加载中…");
    box.append(el("div",{class:"ov-empty"},"正在读取 /api/overview…"));
    renderFlowOverview();
    return;
  }
  if(ov.error || !Array.isArray(ov.projects)){
    setPill("ovState","err","读取失败");
    box.append(el("div",{class:"ov-empty err"},"/api/overview 读取失败：" +
      (ov.error || "没有返回数据") + "。重试，或检查本地服务和设置。"));
    box.append(el("div",{class:"ov-actions"},
      el("button",{class:"btn btn-sm",onclick:()=>loadOverview()},"重试"),
      el("button",{class:"btn btn-sm",onclick:()=>showTab("settings")},"去设置")));
    renderFlowOverview();
    return;
  }
  setPill("ovState","ok","已加载");
  const p = ov.projects.find(x=>x.id===current);
  if(!ov.projects.length){
    box.append(el("div",{class:"ov-empty"},
      "还没有登记任何项目。在下面「添加项目」里填 Git 仓库路径即可，不会改动仓库。"));
  } else if(!p){
    box.append(el("div",{class:"ov-empty"},"未选择项目：请在下方项目列表里点选一个。"));
  } else {
    box.append(el("div",{class:"ov-title"}, p.name || p.id));
    box.append(el("div",{class:"ov-path",title:p.repo_path||""}, p.repo_path || "（没有记录路径）"));
    box.append(el("div",{class:"ov-row"}, el("b",{},"默认分支"),
      el("span",{class:"mono"}, p.default_branch || "main"),
      el("span",{class:"hint inline-hint"}, p.repo_ok ? "仓库正常" : "仓库路径不存在")));
    const kinds = Object.entries(p.counts || {}).filter(([,v])=>v);
    const wrap = el("div",{class:"ov-counts"});
    if(!kinds.length) wrap.append(el("span",{class:"none"},"还没有任务（先完成① 规划并保存任务）"));
    for(const [k,v] of kinds)
      wrap.append(el("span",{class:["BLOCKED","FAILED"].includes(k)?"c-err":""}, (STATUS[k]||k) + " " + v));
    box.append(el("div",{class:"ov-row"}, el("b",{},"状态"), wrap));
  }
  // four-role state from /api/flow, visible on every sub-tab of 项目总览
  box.append(el("div",{class:"ov-row"}, el("b",{},"四角色"),
    el("span",{class:"mini-pill",id:"ovFlowState"},"")));
  box.append(el("div",{class:"ov-flow",id:"ovFlow"}));
  const problems = ov.problems || [];
  if(problems.length){
    setPill("ovState","warn",problems.length + " 项待处理");
    const ul = el("ul",{class:"ov-problems"});
    for(const x of problems.slice(0,6)) ul.append(el("li",{},x));
    box.append(el("div",{class:"ov-row"}, el("b",{},"配置问题"), ul));
    box.append(el("div",{class:"ov-actions"},
      el("button",{class:"btn btn-sm primary",onclick:()=>showTab("settings")},"去模型设置"),
      el("button",{class:"btn btn-sm",onclick:()=>start("config_check")},"检查配置")));
  } else {
    box.append(el("div",{class:"ov-ok"},"✓ 配置就绪，没有待处理的问题"));
  }
  // latest run: /api/jobs only (no /api/dashboard dependency)
  const lastRun = (ovJobs.length ? ovJobs : (jobsCache || []))[0];
  box.append(el("div",{class:"ov-row"}, el("b",{},"最近运行"),
    lastRun
      ? el("span",{}, lastRun.label + " · " + (JOBST[lastRun.status]||lastRun.status) + " · " +
          new Date(lastRun.started*1000).toLocaleTimeString("zh-CN",{hour12:false}))
      : el("span",{class:"ov-empty"},"本次启动还没有运行记录")));
  // latest error: /api/errors
  const errText = !errorsState.loaded ? "读取中…"
    : errorsState.msg ? "读取失败：" + errorsState.msg
    : errorsState.count ? errorsState.count + " 条（见「最近错误」）" : "没有新的错误";
  box.append(el("div",{class:"ov-row"}, el("b",{},"最近错误"),
    el("span",{class:errorsState.msg?"c-err":errorsState.count?"c-warn":"ov-empty"}, errText)));
  // 运行历史 is a secondary entry: a link, not another main tab
  if(ov.projects.length)
    box.append(el("div",{class:"ov-actions"},
      el("button",{class:"btn btn-sm",onclick:()=>setSubTab("runs")},"查看运行历史（二级）")));
  renderFlowOverview();
}
// "最近运行" card: /api/jobs only
function renderRecentRuns(){
  const box = $("recentRuns"); if(!box) return;
  box.innerHTML = "";
  const runs = ovJobs.length ? ovJobs : (jobsCache || []);
  if(!runs.length){
    box.append(el("div",{class:"empty"},"本次启动还没有运行记录。"));
    return;
  }
  for(const j of runs.slice(0,5)){
    const when = new Date(j.started*1000).toLocaleTimeString("zh-CN",{hour12:false});
    box.append(el("div",{class:"job"+(j.id===jobId?" on":""),onclick:()=>selectJob(j.id)},
      el("span",{class:"dot "+j.status}),
      el("span",{},`${j.label}${j.project?" · "+j.project:""}`),
      el("span",{class:"spacer"}),
      el("span",{class:"empty"},`${JOBST[j.status]||j.status} ${when}`)));
  }
}

// ---------- 项目总览 loader (self-contained: the card loads its own data)
// /api/overview for the project (path, default branch, real counts, config problems),
// /api/flow for the four-role state, /api/jobs for 最近运行 and /api/errors for 最近错误.
// The existing loaders keep their behaviour; this only adds one fetch round so the card is
// complete on every sub-tab (运行历史 included) and after a reload.
async function loadOverview(){
  try {
    const [o, j, er] = await Promise.allSettled([
      api("/api/overview"), api("/api/jobs"), api("/api/errors")]);
    if(o.status === "fulfilled"){ ov = o.value; ovLoaded = true; markNet(true); }
    else { ov = {projects:[], problems:[], error:String(o.reason?.message || o.reason)}; ovLoaded = true; markNet(false); }
    if(j.status === "fulfilled"){ ovJobs = (j.value.jobs || []); renderRecentRuns(); }
    if(er.status === "fulfilled"){
      const d = er.value;
      errorsState = {loaded:true, count:(d.failed_jobs || []).length + (d.errors || []).length, msg:""};
    } else {
      errorsState = {loaded:true, count:0, msg:String(er.reason?.message || er.reason)};
    }
  } catch(e){
    ov = {projects:[], problems:[], error:String(e?.message || e)}; ovLoaded = true;
  }
  renderOverview();
  if(!flowData) pollFlow();
  return ov;
}
function startOverviewLoop(){
  if(window.__aidtOverviewLoop) return;
  window.__aidtOverviewLoop = true;
  const tick = () => {
    if(document.visibilityState!=="visible" || !$("runView").classList.contains("on")) return;
    loadOverview();
  };
  setTimeout(tick, 0);
  setInterval(tick, 5000);
}
// boot: the inline bootstrap at the end of app.html calls this after the page settled.
window.startOverviewLoop = startOverviewLoop;
window.loadOverview = loadOverview;
