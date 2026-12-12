const TOKEN = new URLSearchParams(location.search).get("token");
const H = {"X-Token": TOKEN, "Content-Type": "application/json"};
const $ = id => document.getElementById(id);
const L = (kind,key)=>AIDT.label(kind,key);
const STATUS = AIDT.words.status, JOBST = AIDT.words.job;
const finishedSeen = new Set();
let ov = {projects:[], problems:[]}, current = localStorage.getItem("aidt.project") || "", jobId = null, since = 0, jobsCache = [], issuesGen = 0;

function el(tag, attrs={}, ...kids){ const e=document.createElement(tag);
  for (const [k,v] of Object.entries(attrs)) { if(k==="class") e.className=v; else if(k.startsWith("on")) e[k]=v; else if(v!=null) e.setAttribute(k,v); }
  for (const k of kids.flat()) e.append(k?.nodeType ? k : document.createTextNode(k ?? "")); return e; }
function toast(msg){ const t=$("toast"); t.textContent=msg; t.style.display="block"; clearTimeout(t._h); t._h=setTimeout(()=>t.style.display="none",4000); }
function lockBadge(){ return el("span",{class:"lock-badge"},"需先完成第 1 步"); }
async function api(path, body){
  const r = await fetch(path, body===undefined ? {headers:H} : {method:"POST", headers:H, body:JSON.stringify(body)});
  const d = await r.json().catch(()=>({}));
  if(!r.ok) throw Object.assign(new Error(d.error || ("HTTP "+r.status)), {status:r.status, data:d});
  return d;
}

// ---------- tabs
document.querySelectorAll(".tabs button").forEach(b => b.onclick = () => showTab(b.dataset.tab));
// Deep link: /?view=board|issues|settings opens that view directly — the
// standalone dashboard/settings pages point their 问题 item here.
const initialView = new URLSearchParams(location.search).get("view");
if (["board", "issues", "settings"].includes(initialView)) showTab(initialView);

// ---------- desktop shell marker (macOS)
// The macOS window keeps its native traffic lights; desktop.py fuses
// them over the rail's reserved top strip (.rail-topspace in app.css).
// The strip renders only inside that shell, so mark the body once the
// pywebview bridge reports ready — a plain browser never gets the class.
window.addEventListener("pywebviewready", () => {
  if (window.pywebview?.platform === "cocoa") document.body.classList.add("mac-app");
});
function showTab(tab){
  document.title = ({run:"项目与运行", board:"看板", issues:"问题", settings:"模型设置"}[tab] || "") + " · AI Dev Team";
  document.querySelectorAll(".tabs button").forEach(x=>x.classList.toggle("on", x.dataset.tab===tab));
  $("runView").classList.toggle("on", tab==="run");
  $("issuesView").classList.toggle("on", tab==="issues");
  if(tab==="issues") renderIssues();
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
let issueScope = localStorage.getItem("aidt.issueScope") || "current";
const issuesExpanded = new Set(); // queue items the person opened; kept across live re-renders
const issueTasksCache = new Map();
async function fetchIssueTasks(pid){
  const hit = issueTasksCache.get(pid);
  if(hit && Date.now() - hit.at < 20000) return hit.tasks;
  let tasks = [];
  try {
    const r = await fetch("/api/dashboard?project=" + encodeURIComponent(pid),
                          {headers: {"X-Token": TOKEN}});
    const d = await r.json();
    tasks = d.tasks || [];
  } catch(e){ tasks = []; }
  issueTasksCache.set(pid, {at: Date.now(), tasks});
  return tasks;
}
// Blocked/failed tasks plus tasks parked behind an unmerged dependency.
// Shared with the issues page's "去查看阻塞" jump so it can carry the
// first blocked task id to the flow page (BLOCKED/FAILED come first).
function blockedTasks(tasks){
  const bad = tasks.filter(t => t.status === "BLOCKED" || t.status === "FAILED");
  const byId = new Map(tasks.map(t => [t.id, t]));
  for(const t of tasks){
    if(t.status === "COMPLETED" || bad.includes(t)) continue;
    const unmet = (t.depends_on || "").split(",").map(x => x.trim()).filter(Boolean)
      .filter(dep => { const dt = byId.get(dep); return dt && !dt.merge_sha; });
    if(unmet.length) bad.push({...t, _depWait: unmet});
  }
  return bad;
}
function readiness(tasks){
  // (ok, text) lines + blockers, from board task rows (R3 checklist).
  const lines = [], blockers = [];
  const byId = new Map(tasks.map(t => [t.id, t]));
  const total = tasks.length;
  const done = tasks.filter(t => t.status === "COMPLETED");
  // Verification tasks (run the tests, confirm no breakage) finish with no
  // diff, no merge and no review by design. Counting them as unmerged or
  // unreviewed would block approval of every plan that ends with one.
  const noCode = t => t.status === "COMPLETED" && !t.merge_sha && !t.diff;
  const code = tasks.filter(t => !noCode(t));
  lines.push([done.length === total && total > 0, `任务完成 ${done.length}/${total}`]);
  if(done.length < total) blockers.push(`还有 ${total - done.length} 个任务未完成`);
  const merged = code.filter(t => t.merge_sha);
  if(!code.length) lines.push([true, "无代码任务需要合并"]);
  else {
    lines.push([merged.length === code.length, `已合并 ${merged.length}/${code.length}`]);
    if(merged.length < code.length) blockers.push(`还有 ${code.length - merged.length} 个任务未合并`);
  }
  let worst = null, unreviewed = 0;
  for(const t of code){
    const rv = (t.last_review || "").trim();
    if(!rv){ unreviewed++; continue; }
    const m = rv.match(/(\d+)/);
    if(rv.startsWith("PASS") && m) worst = worst == null ? +m[1] : Math.min(worst, +m[1]);
    else if(!rv.startsWith("PASS")) blockers.push(`${t.id.split(":").pop()} 审核未通过（${rv}）`);
  }
  if(!code.length) lines.push([true, "无代码任务需要审核"]);
  else {
    lines.push([unreviewed === 0,
      unreviewed ? `${unreviewed} 个任务尚无审核记录` : `审核全部通过${worst != null ? "，最低分 " + worst : ""}`]);
    if(unreviewed) blockers.push(`${unreviewed} 个任务尚无审核记录`);
  }
  const depWait = [];
  for(const t of tasks){
    if(t.status === "COMPLETED") continue;
    for(const dep of (t.depends_on || "").split(",").map(x => x.trim()).filter(Boolean)){
      const dt = byId.get(dep);
      if(dt && !dt.merge_sha && !noCode(dt))
        depWait.push(`${t.id.split(":").pop()} 等 ${dep.split(":").pop()} 合并`);
    }
  }
  if(depWait.length){ lines.push([false, "依赖未就绪：" + depWait.join("；")]);
    blockers.push(...depWait); }
  else lines.push([true, "依赖全部就绪"]);
  return {lines, blockers};
}
function renderIssues(){
  const box = $("issuesWrap"); if(!box) return;
  refreshProviderStatus();  // the queue's start/approve buttons follow vendor health too
  box.innerHTML = "";
  const jump = (pid, taskId) => { if(pid !== current){ current = pid;
      localStorage.setItem("aidt.project", pid); renderAll(true); syncBoardProject(); }
    // "去查看" carries the first blocked task id (v10.24): the flow page
    // lands on that task's stage card (v10.25: the strip is gone).
    // Without one it behaves as before (project only).
    if(taskId) pendingFlowTask = taskId;
    showTab("run"); };
  const inScope = pid => issueScope === "all" || pid === current;
  const head = el("div",{class:"row issues-head"},
    el("h2",{class:"page-title"},"问题"),
    el("span",{style:"flex:1"}),
    el("div",{class:"seg"},
      el("button",{class: issueScope === "current" ? "on" : "",
        onclick:()=>{ issueScope = "current"; localStorage.setItem("aidt.issueScope","current"); renderIssues(); }},"当前项目"),
      el("button",{class: issueScope === "all" ? "on" : "",
        onclick:()=>{ issueScope = "all"; localStorage.setItem("aidt.issueScope","all"); renderIssues(); }},"全部项目")));
  // The "去查看" jump (v10.24) used to live in the blocked/failed section
  // below; that section is gone (v10.25 — the board shows the same
  // states), so the entry moves to the header. It carries the first
  // blocked task of the first blocked project in scope.
  const blockedP = (ov.projects || []).filter(p => { const c = p.counts || {};
    return (c.BLOCKED || 0) + (c.FAILED || 0) > 0; }).filter(p => inScope(p.id));
  if(blockedP.length){
    const p0 = blockedP.find(p => p.id === current) || blockedP[0];
    head.append(el("button",{class:"btn btn-sm",onclick: async ()=>{
      const tasks = await fetchIssueTasks(p0.id);
      const bad = blockedTasks(tasks);
      jump(p0.id, bad.length ? bad[0].id : undefined);
    }},"去查看阻塞"));
  }
  box.append(head);
  // ---- needs-decision queue (v10.26) ----
  // Tasks the pipeline escalated instead of re-dispatching (same failure
  // twice, or rework budget spent) surface here, one line each, with the
  // decision question the escalation wrote into last_error. This is NOT the
  // old blocked/failed list (removed in v10.25): only escalations that need
  // a human ruling appear, and the section stays hidden when there are none.
  // v10.47, Fable 1-5: the title carries the count like 待你处理（N）.
  const decTitle = el("h3",{},"需裁决");
  const decSec = el("div",{class:"card"}, decTitle);
  const decGen = ++issuesGen; // guard: renderIssues re-runs on poll
  (async ()=>{
    const rows = [];
    for(const p of (ov.projects || []).filter(p => ((p.counts || {}).BLOCKED || 0) > 0 && inScope(p.id))){
      const tasks = await fetchIssueTasks(p.id);
      for(const t of tasks.filter(t => t.status === "BLOCKED" && (t.last_error || "").startsWith("需裁决")))
        rows.push({p, t});
    }
    if(decGen !== issuesGen) return; // a newer render took over
    if(!rows.length) return; // nothing to rule on: the section stays unmounted
    decTitle.textContent = `需裁决（${rows.length}）`;
    decSec.append(el("div",{class:"hint dec-intro"},"同一失败重复出现或返工次数用完，系统已停止自动重试，等你裁定以哪边为准。"));
    for(const {p, t} of rows){
      // v10.46: ruling actions — the dispute only had a "去查看" jump before,
      // no way to actually decide. Support completes a verification task on
      // its test report; reject requeues the single task. Both confirm first.
      const decide = async (decision, q, okMsg)=>{
        if(!confirm(q)) return;
        try{
          await api("/api/task/dispute", {task: t.id, decision});
          toast(okMsg);
          renderIssues();
        }catch(e){ toast("裁决失败："+e.message); }
      };
      // v10.47, Fable 1-1/1-2/1-3: the two ruling buttons form one group at
      // equal weight; "去查看" is a borderless text link 16px from the
      // group. The task title is the main info (dark, semibold); the
      // project reads as a small grey tag on the same baseline.
      const item = el("div",{class:"dec-item"},
        el("div",{class:"row dec-row"},
          el("span",{class:"dec-title"}, t.title || t.id),
          el("span",{class:"dec-proj"}, p.name || p.id),
          el("span",{style:"flex:1"}),
          el("span",{class:"dec-actions"},
            el("button",{class:"btn btn-sm",onclick:()=>decide("support",
              "支持开发者异议：接受零改动，按测试报告通过该任务吗？只有验证任务能这样通过，通过后任务标记为已完成。",
              "已支持开发者异议，任务按测试报告通过。")},"支持开发者"),
            el("button",{class:"btn btn-sm",onclick:()=>decide("reject",
              "驳回异议：把该任务重新排队再跑一次吗？重试次数会清零。",
              "已驳回异议，任务重新排队。")},"驳回异议")),
          el("button",{class:"btn btn-sm dec-jump",onclick:()=>jump(p.id, t.id)},"去查看 ›")));
      // v10.47, Fable 1-4: the dispute reads as a small amber tag plus dark
      // body text; the "需裁决：" prefix duplicates the card title, so the
      // display drops it. The stored last_error keeps the prefix — the
      // 需裁决 filter depends on startsWith("需裁决").
      const err = (t.last_error || "").replace(/^需裁决：/, "");
      const dm = err.match(/^开发者异议：([\s\S]*)$/);
      const disp = el("div",{class:"dec-dispute"});
      if(dm) disp.append(el("span",{class:"dec-tag"},"开发者异议"), document.createTextNode(dm[1]));
      else disp.textContent = err;
      item.append(disp);
      decSec.append(item);
    }
    // Mount only once the rows are known, ahead of the approval queue:
    // mounting the empty card first and removing it after the fetch flashed
    // an empty "需裁决" card on every poll (v10.42, Fable 1-1). The box
    // holds [head, sec1] at this point, so insert ahead of sec1.
    box.insertBefore(decSec, box.children[1] || null);
  })();
  // ---- approval queue ----
  const pendP = (ov.projects || []).filter(p => { const a = p.acceptance || {};
    return ((a.status === "AWAITING_HUMAN" || a.status === "GAPS") && !a.stale)
        || a.status === "NEEDS_MANAGER_CHECK"; });
  const queue = pendP.filter(p => inScope(p.id));
  const otherN = pendP.length - queue.length;
  let qCount = queue.length + ((draftState && inScope(current)) ? 1 : 0);
  const sec1 = el("div",{class:"card"}, el("h3",{},`待你处理（${qCount}）`));
  if(draftState && inScope(current)){
    sec1.append(el("div",{class:"row"}, el("span",{},(ov.projects.find(p=>p.id===current)||{}).name || current),
      el("span",{class:"hint"},"计划草稿待你批准"),
      el("span",{style:"flex:1"}),
      el("button",{class:"btn btn-sm primary",onclick:()=>{ showTab("run");
        setTimeout(()=>document.querySelector(".draft-card")?.scrollIntoView({behavior:"smooth", block:"start"}), 80); }},"去批准")));
  }
  for(const p of queue){
    const a = p.acceptance || {};
    const detail = el("div",{class:"queue-detail", hidden:""});
    const item = el("div",{class:"queue-item"});
    const actLabel = a.status === "NEEDS_MANAGER_CHECK" ? "查看并启动验收"
      : a.status === "GAPS" ? "查看验收缺口" : "查看验收";
    const buildDetail = async ()=>{
      if(detail.dataset.built) return;
      detail.dataset.built = "1";
      detail.append(el("div",{class:"hint"},"正在读取任务数据…"));
      const tasks = await fetchIssueTasks(p.id);
      detail.innerHTML = "";
      if(tasks.length){
        const {lines, blockers} = readiness(tasks);
        const list = el("div",{class:"ready-list"});
        for(const [ok, txt] of lines)
          list.append(el("div",{class:"ready-line"}, el("span",{class: ok ? "c-ok" : "c-warn"}, ok ? "✓" : "○"), txt));
        detail.append(list);
        if(blockers.length)
          detail.append(el("div",{class:"hint",style:"color:var(--warn)"},"未就绪：" + blockers.join("；")));
        const card = acceptanceCard(p, busy(), true);
        if(blockers.length){
          const btn = [...card.querySelectorAll("button")].find(b => b.textContent.includes("验收通过"));
          if(btn){ btn.disabled = true; btn.title = "未就绪：" + blockers[0]; }
        }
        detail.append(card);
      } else {
        detail.append(el("div",{class:"empty"},"读不到该项目的任务数据。"));
        detail.append(acceptanceCard(p, busy(), true));
      }
    };
    const toggleBtn = el("button",{class:"btn btn-sm primary",onclick:async e=>{
        const open = detail.hidden;
        detail.hidden = !open; e.target.textContent = open ? "收起" : actLabel;
        if(open){ issuesExpanded.add(p.id); await buildDetail(); }
        else issuesExpanded.delete(p.id);
      }}, actLabel);
    item.append(el("div",{class:"row"}, el("span",{}, p.name || p.id),
      el("span",{class:"hint"}, a.status === "GAPS" ? "验收发现缺口"
        : a.status === "NEEDS_MANAGER_CHECK" ? "Manager 验收待进行" : "等你人工验收"),
      el("span",{style:"flex:1"}),
      toggleBtn));
    item.append(detail);
    sec1.append(item);
    if(issuesExpanded.has(p.id)){
      detail.hidden = false; toggleBtn.textContent = "收起"; buildDetail();
    }
  }
  // Fully empty (v10.44, Fable 1-5): a centred block with a check badge
  // and a button to the run page, instead of the old single-line row.
  // With other projects still waiting, keep the old two hint lines.
  if(!qCount && !otherN){
    sec1.append(el("div",{class:"issues-empty"},
      el("span",{class:"issues-empty-ic"},"✓"),
      el("span",{class:"hint"},"没有等你处理的事。"),
      el("button",{class:"btn btn-sm",onclick:()=>showTab("run")},"去运行页看看")));
  } else if(!qCount){
    sec1.append(el("span",{class:"hint"},"没有等你处理的事。"));
  }
  if(otherN > 0) sec1.append(el("div",{class:"hint"},`另有 ${otherN} 个项目也在等你处理，切到「全部项目」查看。`));
  box.append(sec1);
}
document.addEventListener("keydown", e => {
  if((e.metaKey || e.ctrlKey) && e.key === ","){ e.preventDefault(); showTab("settings"); }
});
function cmdkItems(){
  const items=[];
  const view=(tab,ttl,kw)=>items.push({cat:"视图",ttl,kw,run:()=>showTab(tab)});
  view("run","项目与运行","run yunxing 运行 总览");
  view("board","看板","board kanban 看板 任务");
  view("issues","问题 · 待你处理","issues wenti 问题 待处理 验收 队列");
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
// ---------- project popover + add-project dialog
if($("sbProjBtn")) $("sbProjBtn").onclick = e => { e.stopPropagation(); const p = $("projPop"), b = $("sbProjBtn"); if(!p) return;
  if(p.hidden){ const r = b.getBoundingClientRect(); p.style.top = (r.bottom + 4) + "px"; p.style.left = r.left + "px"; p.hidden = false; }
  else p.hidden = true; };
document.addEventListener("click", e => { const p = $("projPop"); if(p && !p.hidden && !p.contains(e.target)) p.hidden = true; });
if($("projMaskClose")) $("projMaskClose").onclick = () => { $("projMask").hidden = true; };
if($("projMask")) $("projMask").addEventListener("click", e => { if(e.target.id === "projMask") $("projMask").hidden = true; });
$("keysClose").onclick=()=>{ $("keysHelp").hidden=true; };
$("keysHelp").addEventListener("click",e=>{ if(e.target.id==="keysHelp") $("keysHelp").hidden=true; });
document.addEventListener("keydown",e=>{
  if(e.key==="Escape" && !$("keysHelp").hidden){ $("keysHelp").hidden=true; return; }
  const tag=(e.target.tagName||"").toLowerCase();
  if(tag==="input"||tag==="textarea"||tag==="select"||e.target.isContentEditable) return;
  if(e.metaKey||e.ctrlKey||e.altKey) return;
  if(e.key==="1") showTab("run");
  else if(e.key==="2") showTab("board");
  else if(e.key==="3") showTab("issues");
  else if(e.key==="4") showTab("settings");
  else if(e.key==="?") $("keysHelp").hidden = !$("keysHelp").hidden;
});

// ---------- overview
let lastOvAt = 0, netErrs = 0;
function markNet(ok){
  netErrs = ok ? 0 : netErrs + 1;
  const b = $("connBanner");
  if(b) b.hidden = netErrs < 2;
}
let ocCheckedAt = 0, ocMissing = 0;
async function refreshOcMissing(){
  const now = Date.now(); if(now - ocCheckedAt < 30000) return; ocCheckedAt = now;
  try { const r = await api("/api/opencode-config");
    ocMissing = (r.needed || []).filter(x => !x.present).length; } catch(e){ /* keep last known */ }
}
async function refresh(){
  if(document.visibilityState==="hidden") return;   // don't spawn git just for a hidden tab
  lastOvAt = Date.now();
  try { ov = await api("/api/overview"); ovLoaded = true; markNet(true); } catch(e){ markNet(false); return; }
  await refreshOcMissing();
  const nProb = (ov.problems || []).length + ocMissing;
  // The settings nav item carries a red dot while anything is missing, so
  // the signal survives the rail being collapsed to an icon bar.
  const sd = $("setDot"); if(sd) sd.hidden = !nProb;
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
  $("replayTime").textContent = chrono[v] ? ("回放到 " + fmtMDHM(chrono[v].created_at || "")) : "";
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
let replayDragging = false;
$("replayRange")?.addEventListener("pointerdown", ()=>{ replayDragging = true; });
window.addEventListener("pointerup", ()=>{ replayDragging = false; });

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
        el("span",{class:"tl-time"}, fmtMDHM(it.created_at || "")),
        el("span",{class:"tl-text"}, timelineText(it)));
      if(it.task_id) row.onclick = () => openTaskOnBoard(it.task_id);
      box.append(row);
    }
    if(replayOn && !replayDragging) applyReplay();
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
let lastRenderedProject = null;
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
  if(!force && (active==="req" || active==="accnote" || active==="flowaccnote"
      || document.activeElement?.classList?.contains("draft-title"))) return;
  lastKey = key;
  const projectChanged = current !== lastRenderedProject;
  // Polling re-renders rebuild #detail from scratch: emptying it destroys
  // the browser's own scroll anchor, so when the rebuilt content above
  // the viewport changes height (e.g. the draft panel appearing adds
  // ~230px), the same scrollTop shows different content and the user
  // loses their reading position (v10.43). Keep the position two ways:
  // the scrollTop value itself, and the topmost visible card (keyed by
  // its heading) put back at the same viewport offset. The run page
  // scrolls inside .mid on wide layouts and inside #runView on narrow
  // ones (max-width 1100px, where .mid is overflow:visible); cover both.
  // Only switching to another project resets to the top.
  const scrollers = [$("runView"), $("detail")?.closest(".mid")].filter(Boolean);
  const anchors = scrollers.map(el => scrollAnchor(el));
  const keepScroll = projectChanged ? null : scrollers.map(el => el.scrollTop);
  renderDetail();
  renderFlowAcc();
  // The issues page used to freeze at the moment it was opened: a running
  // acceptance never showed up and its button stayed clickable. Re-draw it
  // with the rest, inside the same scroll save/restore; expanded queue items
  // are kept open by issuesExpanded.
  if($("issuesView")?.classList.contains("on")) renderIssues();
  if(keepScroll !== null) scrollers.forEach((el, i) => restoreScrollAnchor(el, anchors[i], keepScroll[i]));
  lastRenderedProject = current;
}
// The topmost visible card inside a scroller, keyed by its heading, so a
// full rebuild can put the same content back under the viewport even when
// the content above it changed height. Returns null when the scroller is
// hidden or no headed card is visible; the caller then falls back to the
// plain scrollTop value.
function scrollAnchor(scroller){
  if(!scroller || !scroller.clientHeight) return null;
  const top = scroller.getBoundingClientRect().top;
  // First card that STARTS in view: a tall card merely extending into the
  // viewport (e.g. the flow card, whose top sits far above) is a bad
  // anchor — it sits above where #detail changes height, so restoring it
  // moves nothing while the content below it shifts.
  for(const c of scroller.querySelectorAll(".card")){
    const r = c.getBoundingClientRect();
    if(r.top < top - 1) continue;
    const key = c.querySelector("h3")?.textContent.trim();
    if(!key) continue;
    return {key, dy: r.top - top};
  }
  return null;
}
function restoreScrollAnchor(scroller, anchor, fallbackTop){
  if(!scroller || !scroller.clientHeight){ return; }
  if(anchor){
    for(const c of scroller.querySelectorAll(".card")){
      if((c.querySelector("h3")?.textContent.trim() || "") !== anchor.key) continue;
      const top = scroller.getBoundingClientRect().top;
      scroller.scrollTop += (c.getBoundingClientRect().top - top) - anchor.dy;
      return;
    }
  }
  scroller.scrollTop = fallbackTop;
}
let ovLoaded = false;
/* Project switching: the status bar shows the current project name; clicking
   it opens a popover listing all projects, with 添加项目 as the last row. */
function renderProjects(){
  const btn = $("sbProjBtn"), pop = $("projPop");
  const cur = (ov.projects || []).find(x=>x.id===current);
  if(btn) btn.textContent = ov.projects.length ? (cur ? (cur.name || cur.id) : "未选择项目") : "还没有项目";
  if(!pop) return;
  pop.innerHTML = "";
  for(const p of ov.projects){
    const item = el("button",{class:"pp-item"+(p.id===current?" on":"")},
      el("b",{}, (p.id===current ? "✓ " : "") + (p.name || p.id)),
      el("span",{class:"pp-path",title:p.repo_path||""}, p.repo_path || ""));
    item.onclick = () => { pop.hidden = true;
      if(p.id !== current){ current = p.id; localStorage.setItem("aidt.project", current);
        $("req") && ($("req").id = "req-old"); renderAll(true); syncBoardProject(); } };
    pop.append(item);
  }
  const add = el("button",{class:"pp-item pp-add"},"＋ 添加项目");
  add.onclick = () => { pop.hidden = true; if($("projMask")) $("projMask").hidden = false; };
  pop.append(add);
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
// Step titles carry a round number badge (UI review R-4): the ①②③④
// characters are thin, small and read like the rail's 问题 icon. The badge
// is the circle, so its content is a plain digit — a circled glyph inside a
// circle drew a second ring.
function stepHead(num, title, extra, state){
  // The character stays inside the badge, so headings still read
  // "1 需求" (tests and handlers match that text) — only its shape changes.
  // Badge and title are two flex items on the heading's centre line, so the
  // circle and the text share one vertical axis. The leading space keeps
  // textContent reading "1 需求" (tests and handlers match that text).
  // The leading space is part of the title text (keeps "1 需求" readable
  // for tests and screen readers), so the heading's own gap drops to 4px:
  // 4 + one space ≈ the 8px the badge/title pair should read as.
  // state picks one of three badge readings (UI review Top-5 #1): done =
  // green tick, current = solid blue (the default), locked = grey outline
  // for steps not reached yet. Four identical blue badges left the
  // reader unable to tell where the pipeline currently stands.
  const badgeCls = state === "done" ? "stepnum is-done"
    : state === "locked" ? "stepnum is-locked" : "stepnum";
  const badgeTitle = state === "done" ? "已完成" : state === "locked" ? "尚未到达" : null;
  // Digit and tick are sibling spans: the badge grid centres whichever
  // one CSS shows. The tick is an SVG path authored centred in its
  // viewBox, so it lands in the circle's centre at any size — a font
  // ✓ glyph's ink sits off-centre in its em box and cannot be centred
  // by alignment alone.
  const badge = el("span",{class:badgeCls, title:badgeTitle},
    el("span",{class:"stepdigit"}, num));
  if(state === "done"){
    const tick = el("span",{class:"stepcheck","aria-hidden":"true"});
    tick.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.8l4.2 4.2L19 7.2"/></svg>';
    badge.append(tick);
  }
  return el("h3",{class:"stephead"}, badge,
    el("span",{class:"steptitle"}, " " + title), extra || "");
}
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
  const allDone = planned && (p.total || 0) > 0 && (c.COMPLETED || 0) >= (p.total || 0);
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
    // A run needs at least one reachable Developer: with none, the
    // approve-and-run button is disabled; with some down, it stays usable
    // but names the ones whose tasks would fail. "仅批准" saves only, so
    // it never needs a Developer. No flow data yet fails open.
    const devs = flowData?.developers || [];
    const downDevs = devs.filter(dev => !devAvail(dev).ok);
    const noDevAv = !!flowData && devs.length > 0 && downDevs.length >= devs.length;
    panel.append(el("div",{class:"row",style:"margin-top:10px"},
      el("button",{class:"btn primary",disabled:(running||!keptCount||noDevAv)?"":null,
        title: noDevAv ? "没有可用的开发角色：全部开发者的厂商都未连接" : "",
        onclick:()=>approveDraft(true)},"批准并开始开发"),
      el("button",{class:"btn",disabled:running||!keptCount?"":null,onclick:()=>approveDraft(false)},"仅批准"),
      el("button",{class:"btn danger",onclick:()=>{ if(confirm("丢弃这份计划草稿？")) discardDraft(); }},"丢弃草稿"),
      el("span",{class:"hint"},`批准后保存 ${keptCount} 个任务`)));
    if(downDevs.length)
      panel.append(el("div",{class:"c-warn",style:"margin-top:6px;font-size:var(--text-sm)"},
        `⚠ 以下开发角色不可用：${downDevs.map(dev => { const a = devAvail(dev);
          return `${dev.id}（${a.provider} ${a.label}）`; }).join("、")}，他们的任务会失败。`));
    box.append(panel);
  }

  const req = el("textarea",{id:"req"});
  req.dataset.project = current;
  req.value = keepReq ?? (localStorage.getItem("aidt.req."+current) || "");
  req.oninput = () => localStorage.setItem("aidt.req."+current, req.value);
  const stepsGrid = el("div",{class:"steps-grid"});
  const integ = p.integration, acc = p.acceptance || {};
  const reqSum = (req.value || "").trim().split("\n")[0].slice(0, 80);
  const s1Card = foldable(el("div",{class:"card"+(planned?" step-done":" step-current")}, stepHead("1","需求","",planned?"done":"current"),
    el("div",{class:"fold-sum"}, reqSum ? "需求：" + reqSum : "还没写需求，展开填写。"),
    reqSum ? "" : el("div",{class:"hint",style:"margin-bottom:6px"},"写下这次要做的事，然后生成计划草稿。"),
    req,
    el("div",{class:"row",style:"margin-top:10px"},
      el("button",{class:"btn"+(planned?"":" primary"),disabled:running?"":null,onclick:()=>start("plan",{project:p.id,request:req.value,draft:true})},"生成计划草稿")),
    allDone ? el("div",{class:"hint",style:"margin-top:6px"},"上一计划的任务已全部完成，可以写新需求了。") : ""), "s1",
    // An empty requirement keeps the card open: the fold-sum one-liner
    // ("还没写需求，展开填写。") put the product's entry point below an
    // error banner in weight (UI review P1).
    !!reqSum && (!!draftState || (planned && !allDone)));
  $("step1").replaceChildren(s1Card);

  // Only the primary action is always shown; the repair actions appear when
  // the state they fix actually exists (merge queue non-empty, tasks left
  // mid-flight with nothing running, blocked tasks).
  // One filled button per page (UI review R-3): 开发 is only primary while
  // it is the step the user should take; once the round is accepted it
  // drops to a bordered secondary.
  const devBtns = [el("button",{class:"btn" + (planned && !allDone && acc.status!=="APPROVED" ? " primary" : ""),disabled:devDisabled?"":null,onclick:()=>start("run",{project:p.id,mode:"opencode"})},"开始正式开发")];
  if(c.MERGE_QUEUED) devBtns.push(el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>start("merge",{project:p.id})},"处理合并队列"));
  if(!running && ((c.ASSIGNED||0) + (c.RUNNING||0)) > 0) devBtns.push(el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>start("recover")},"恢复中断任务"));
  if(c.BLOCKED) devBtns.push(el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>{ if(confirm("把最新计划里阻塞的任务重新排队？旧计划的任务不受影响。")) start("retry_blocked",{project:p.id}); }},"重试阻塞任务"));
  const devDone = planned && (allDone || (acc.status==="APPROVED" && !acc.stale));
  stepsGrid.append(foldable(el("div",{class:"card"+(!planned?" step-locked":devDone?" step-done":" step-current")}, stepHead("2","开发", planned?"":lockBadge(), !planned?"locked":devDone?"done":"current"),
    el("div",{class:"row"}, ...devBtns),
    allDone ? el("div",{style:"margin-top:8px"}, el("span",{class:"mergechip done"},"✓ 本轮任务已全部完成")) : "",
    (ov.concurrency || ov.process_probe === false) ? el("div",{class:"hint"},
      (ov.concurrency ? `有效并发 ${ov.concurrency.effective}（配置 ${ov.concurrency.configured}，Developer ${ov.concurrency.developers}${ov.concurrency.provider_limit!=null?`，提供商限制 ${ov.concurrency.provider_limit}`:""}）` : "")
      + (ov.process_probe === false ? "系统进程探测不可用：中断的租约只会在到期后恢复。" : "")) : ""), "s2", false));

  const accCard = slimAcceptance(p, acc);
  accCard.id = "acceptCard";
  stepsGrid.append(accCard);

  const canMerge = acc.status==="APPROVED" && !running;
  const mergeReady = canMerge && !!(integ && integ.commits.length);
  const mergeDone = planned && acc.status==="APPROVED" && !acc.stale && !(integ && integ.commits.length);
  stepsGrid.append(foldable(el("div",{class:"card"+(!planned?" step-locked":mergeDone?" step-done":mergeReady?" step-current":"")}, stepHead("4","检查集成分支，合并到 main", planned?"":lockBadge(), !planned||(!mergeDone&&!mergeReady)?"locked":mergeDone?"done":"current"),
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
    ] : planned ? el("div",{class:"empty"}, integ ? "集成分支没有未合并到 main 的提交。" : "还没有完成合并的任务。") : ""), "s4", planned && !(integ && integ.commits.length)));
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
let dcComments = [], dcProject = null;
function dcLoad(pid){
  dcProject = pid;
  try { dcComments = JSON.parse(localStorage.getItem("aidt.dc." + pid) || "[]"); }
  catch(e){ dcComments = []; }
  dcRender();
}
function dcSave(){
  localStorage.setItem("aidt.dc." + dcProject, JSON.stringify(dcComments));
  dcRender();
}
function dcRender(){
  const panel = $("diffComments"), list = $("dcList");
  if(!panel || !list) return;
  panel.hidden = $("diffMask") ? $("diffMask").hidden : !dcComments.length;
  list.innerHTML = "";
  dcComments.forEach((c, i) => {
    list.append(el("div",{class:"dc-item"},
      el("span",{class:"mono dc-loc"}, c.file + " · " + c.line.slice(0, 60)),
      el("span",{class:"dc-text"}, c.text),
      el("button",{class:"btn btn-sm",onclick:()=>{ dcComments.splice(i, 1); dcSave(); }},"删除")));
  });
}
async function dcSend(){
  const msg = $("dcMsg");
  if(!dcComments.length) return;
  msg.textContent = "正在发回…";
  let tasks = [];
  try {
    const r = await fetch("/api/dashboard?project=" + encodeURIComponent(dcProject),
                          {headers: {"X-Token": TOKEN}});
    tasks = (await r.json()).tasks || [];
  } catch(e){ /* mapping falls back to the acceptance note */ }
  const byTask = new Map(), unmapped = [];
  for(const c of dcComments){
    const owners = tasks.filter(t => (t.owned_files || []).includes(c.file));
    if(owners.length === 1){
      if(!byTask.has(owners[0])) byTask.set(owners[0], []);
      byTask.get(owners[0]).push(c);
    } else unmapped.push(c);
  }
  let sent = 0, reopened = 0;
  for(const [t, cs] of byTask){
    const text = "人工 diff 评论（集成分支）：" + cs.map(c =>
      `\n- ${c.file}「${c.line.slice(0, 80)}」→ ${c.text}`).join("");
    try {
      await api("/api/task/note", {task: t.id, text});
      sent++;
      if(t.status === "COMPLETED"){
        await api("/api/task/reopen", {task: t.id, reason: "人工 diff 评论返工"});
        reopened++;
      }
    } catch(e){ unmapped.push(...cs); }
  }
  if(unmapped.length){
    const key = "aidt.accnote." + dcProject;
    const prev = localStorage.getItem(key) || "";
    const extra = unmapped.map(c => `[diff 评论] ${c.file}「${c.line.slice(0, 60)}」→ ${c.text}`).join("\n");
    localStorage.setItem(key, (prev ? prev + "\n" : "") + extra);
  }
  dcComments = []; dcSave();
  msg.textContent = "";
  toast(`已发回 ${sent} 个任务${reopened ? `（${reopened} 个已重新打开）` : ""}` +
    (unmapped.length ? `；${unmapped.length} 条没匹配到任务，已存入验收意见` : "") +
    "。下次运行时 Developer 会先处理这些评论。");
}
async function showIntegrationDiff(p){
  const mask=$("diffMask"), files=$("diffFiles"), body=$("diffBody");
  $("diffTitle").textContent = `${p.integration.branch} → ${p.default_branch||"main"}`;
  files.innerHTML=""; body.textContent="加载中…"; mask.hidden=false;
  dcLoad(p.id);
  diffRelease = trapFocus(mask, closeDiff);
  let d;
  try { d = await api("/api/integration/diff?project="+encodeURIComponent(p.id)); }
  catch(e){ body.textContent = "读取失败：" + e.message; return; }
  const n = (x)=> x==null ? "二进制" : x;
  files.append(el("div",{},`${d.files.length} 个文件`));
  for(const f of d.files) files.append(el("div",{}, el("span",{class:"add"},`+${n(f.added)} `), el("span",{class:"del"},`-${n(f.removed)} `), f.path));
  body.innerHTML="";
  if(!d.patch){ body.textContent="没有改动。"; return; }
  let curFile = "";
  for(const line of d.patch.split("\n")){
    const c = line.startsWith("diff --git") ? "f" : line.startsWith("@@") ? "h"
      : line.startsWith("+") && !line.startsWith("+++") ? "a" : line.startsWith("-") && !line.startsWith("---") ? "d" : "";
    if(c === "f"){ const mm = line.match(/ b\/(.+)$/); if(mm) curFile = mm[1]; }
    const s = document.createElement("span"); if(c) s.className=c; s.textContent = line + (c ? "" : "\n");
    if(curFile && (c === "a" || c === "d" || c === "")){
      s.dataset.file = curFile; s.title = "点击给这一行加评论";
      s.addEventListener("click", () => {
        if(s.nextElementSibling?.classList?.contains("dc-editor")){ s.nextElementSibling.remove(); return; }
        const ed = el("div",{class:"dc-editor"},
          el("input",{type:"text", placeholder:"评论这一行…", class:"dc-input"}),
          el("button",{class:"btn btn-sm primary",onclick:()=>{
            const v = ed.querySelector(".dc-input").value.trim();
            if(v){ dcComments.push({file: curFile, line: line.trim(), text: v}); dcSave(); }
            ed.remove(); }},"添加"),
          el("button",{class:"btn btn-sm",onclick:()=>ed.remove()},"取消"));
        s.after(ed);
        ed.querySelector(".dc-input").focus();
      });
    }
    body.append(s);
  }
  if(d.truncated) body.append(el("div",{class:"h"},"…太长，只显示了前一部分。"));
}
$("diffClose").onclick = closeDiff;
$("dcClear").onclick = () => { dcComments = []; dcSave(); };
$("dcSend").onclick = dcSend;
$("diffMask").onclick = (e)=>{ if(e.target.id==="diffMask") closeDiff(); };

function slimAcceptance(p, acc){
  // The run page keeps only a pointer; the approval itself (readiness
  // checklist, Manager report, note, decide buttons) lives in the issues
  // queue, which is the single place the user acts on it (R3).
  const plannedAcc = (p.total || 0) > 0;
  const accepted = acc.status === "APPROVED" && !acc.stale;
  const accCurrent = !acc.stale && (acc.status==="NEEDS_MANAGER_CHECK" || acc.status==="AWAITING_HUMAN" || acc.status==="GAPS");
  const card = el("div",{class:"card"+(!plannedAcc?" step-locked":accepted?" step-done":accCurrent?" step-current":"")},
    stepHead("3","整体验收","", !plannedAcc?"locked":accepted?"done":accCurrent?"current":"locked"));
  const line = el("div",{class:"mini"},
    el("span",{class: accepted ? "c-ok" : ""}, ACC[acc.status] || acc.status),
    acc.stale ? el("span",{class:"c-warn"},"集成分支有新改动，需要重新验收") : "");
  if(acc.status === "IN_PROGRESS")
    line.append(el("span",{}, `还有 ${(acc.pending || []).length} 个任务没完成`));
  card.append(line);
  if((acc.status === "AWAITING_HUMAN" || acc.status === "GAPS") && !acc.stale)
    card.append(el("div",{class:"row",style:"margin-top:8px"},
      el("button",{class:"btn primary",onclick:()=>showTab("issues")},"去验收 →"),
      el("span",{class:"hint"},"就绪清单、验收报告和决定都在问题页的队列里")));
  else if(acc.status === "NEEDS_MANAGER_CHECK"){
    const mAv = roleAvail("manager");
    card.append(el("div",{class:"row",style:"margin-top:8px"},
      el("button",{class:"btn primary",disabled:(busy()||!mAv.ok)?"":null,
        title: mAv.ok ? "" : `Manager 不可用：${mAv.provider} ${mAv.label}`,
        onclick:()=>start("acceptance",{project:p.id})},"开始 Manager 验收"),
      ...(acc.needs_reverify
        ? [el("button",{class:"btn",disabled:busy()?"":null,onclick:()=>start("reverify",{project:p.id}),
              title:"测试证据过期或缺失：重跑验证任务，生成一份带当前版本号的报告"},"重新验证")] : []),
      el("span",{class:"hint"}, !mAv.ok ? `Manager 不可用：${mAv.provider} ${mAv.label}`
        : acc.needs_reverify ? "测试证据过期，先重新验证"
        : "报告出来后，在问题页的队列里看就绪清单并做决定")));
  }
  else if(acc.status === "NO_PLAN")
    card.append(el("div",{class:"hint",style:"margin-top:6px"},"还没有计划。"));
  return card;
}

const ACC = AIDT.words.acceptance;
const CRIT = Object.fromEntries(Object.entries(AIDT.colors).map(([k,v])=>[k,[AIDT.label("criterion",k),v]]));
const BY = AIDT.words.decidedBy;
function acceptanceCard(p, running, planned){
  const acc = p.acceptance || {status:"NO_PLAN"};
  // The Manager model failed this check and assigned no tasks: approving
  // would bless program checks alone, so the button is not clickable.
  const modelDown = acc.manager?.payload?.manager_model_ok === false;
  const mAv = roleAvail("manager");
  const rejDown = downReason(["manager", "architect"]);
  const accDoneState = planned && acc.status==="APPROVED" && !acc.stale;
  const accNowState = planned && !acc.stale && (acc.status==="NEEDS_MANAGER_CHECK" || acc.status==="AWAITING_HUMAN" || acc.status==="GAPS");
  const card = el("div",{class:"card"+(planned?(accDoneState?" step-done":accNowState?" step-current":"") : " step-locked")}, stepHead("3","整体验收", planned?"":lockBadge(), !planned?"locked":accDoneState?"done":accNowState?"current":"locked"),
    el("div",{class:"mini"}, el("span",{},ACC[acc.status]||acc.status), acc.stale? el("span",{class:"c-warn"},"集成分支有新改动，需要重新验收"):""));
  if(acc.progress?.running){
    const STEP={tests:"跑测试",commands:"跑验收命令",contract:"校验契约",changes:"汇总改动",manager:"Manager 逐条对照",report:"生成报告"};
    const since = acc.progress.since ? new Date(acc.progress.since.replace(" ","T")+"Z").toLocaleTimeString("zh-CN",{hour12:false}) : "";
    card.append(el("div",{class:"hint"},"正在进行："+(STEP[acc.progress.step]||"准备中")+(since?" · 开始于 "+since:"")));
  }
  if(acc.status==="NO_PLAN"){ return card; }
  if(acc.status==="IN_PROGRESS"){ card.append(el("div",{class:"hint"},`还有 ${acc.pending.length} 个任务没完成：${acc.pending.join(", ")}`)); return card; }
  if(acc.checks?.length){
    const det=el("details",{class:"more","data-det-key":"acc-checks:"+p.id},el("summary",{},"将执行的验收检查（完整命令）"));
    for(const chk of acc.checks) det.append(el("div",{class:"mono",style:"padding:3px 0;white-space:pre-wrap"},
      chk.kind==="command" ? "$ "+chk.display : "人工："+chk.display));
    card.append(det);
  }
  card.append(el("div",{class:"row",style:"margin:8px 0"},
    el("button",{class:"btn"+(acc.status==="NEEDS_MANAGER_CHECK"?" primary":""),disabled:(running||!mAv.ok)?"":null,
      title: mAv.ok ? "" : `Manager 不可用：${mAv.provider} ${mAv.label}`,
      onclick:()=>start("acceptance",{project:p.id})},
      acc.manager ? "重新做 Manager 验收" : "开始 Manager 验收"),
    ...(acc.status==="NEEDS_MANAGER_CHECK" && acc.needs_reverify
      ? [el("button",{class:"btn",disabled:running?"":null,onclick:()=>start("reverify",{project:p.id}),
            title:"测试证据过期或缺失：重跑验证任务，生成一份带当前版本号的报告"},"重新验证"),
         el("span",{class:"hint"},"测试证据过期，先重新验证")] : [])));
  const m = acc.manager?.payload;
  if(acc.check_results?.length){
    const det=el("details",{class:"more","data-det-key":"acc-results:"+p.id},el("summary",{},"验收命令执行结果（输出）"));
    for(const r of acc.check_results){
      const ok = r.refused ? false : (!r.timed_out && r.exit_code===0);
      det.append(el("div",{class:"mono",style:"padding:3px 0"},
        el("b",{class:ok?"c-ok":"c-err"},(ok?"✓ ":"✗ ")+r.command),
        el("span",{class:"c-mute"},r.refused?` · 未执行：${r.refused}`
          :` · 退出码 ${r.exit_code}${r.timed_out?" · 超时":""} · ${(r.duration_s||0).toFixed(1)}s`),
        (!ok && r.output_tail) ? codeBlock(r.output_tail) : ""));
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
    const note = el("textarea",{id:"accnote"});
    note.value = localStorage.getItem("aidt.accnote."+p.id) || "";
    note.oninput = () => localStorage.setItem("aidt.accnote."+p.id, note.value);
    card.append(el("label",{},"你的验收意见"), note,
      el("div",{class:"row",style:"margin-top:8px"},
        el("button",{class:"btn primary",disabled:(running||modelDown)?"":null,
          title: modelDown ? "Manager 模型没有响应：先充值或更换 Manager 模型，再重新做 Manager 验收" : "",
          onclick:()=>{
          const force = acc.status==="GAPS";
          if(force && !confirm("Manager 发现了缺口，仍然验收通过？")) return;
          start("accept",{project:p.id,note:note.value,force}); }},"验收通过"),
        el("button",{class:"btn danger",disabled:(running||rejDown)?"":null,
          title: rejDown || "",
          onclick:()=>{
          if(note.value.trim().length<2){ toast("请先写下哪里不对"); return; }
          if(confirm("打回并让 Manager 和 Architect 规划新任务？")) start("reject",{project:p.id,note:note.value,replan:true}); }},"打回并生成新任务")));
    if(acc.human) card.append(el("div",{class:"hint"},`上次决定：${acc.human.verdict==="APPROVED"?"通过":"打回"}${acc.human.payload?.note?"（"+acc.human.payload.note+"）":""}`));
  }
  return card;
}

function flowAccCheckResults(acc){
  // Command evidence for the pinned card: rendered expanded, no <details>
  // for the user to open first (that extra click is what this card removes).
  const box = el("div",{class:"col",style:"gap:2px;margin-top:6px"});
  for(const r of acc.check_results){
    const ok = r.refused ? false : (!r.timed_out && r.exit_code===0);
    box.append(el("div",{class:"mono",style:"padding:3px 0"},
      el("b",{class:ok?"c-ok":"c-err"},(ok?"✓ ":"✗ ")+r.command),
      el("span",{class:"c-mute"},r.refused?` · 未执行：${r.refused}`
        :` · 退出码 ${r.exit_code}${r.timed_out?" · 超时":""} · ${(r.duration_s||0).toFixed(1)}s`),
      (!ok && r.output_tail) ? codeBlock(r.output_tail) : ""));
  }
  return box;
}

function renderFlowAcc(){
  // Pinned acceptance card on the flow page: the Manager check now starts by
  // itself when a run finishes, and once it is done the full result and the
  // human decision live here — no detour via the issues queue, no expanding.
  // Other states render nothing; the run page's slim step-3 card already gives
  // the one-line status for those.
  const box = $("flowAcc"); if(!box) return;
  const p = (ov.projects || []).find(x => x.id === current);
  const acc = p?.acceptance;
  box.innerHTML = "";
  if(!p || !acc) return;
  if(acc.status === "NEEDS_MANAGER_CHECK"){
    // Pinned status card, not the step itself: no step number here, so the
    // page does not read 1 → 3 (the numbered sequence lives in the steps).
    const card = el("div",{class:"card"}, el("h3",{},"整体验收"));
    card.append(el("div",{class:"mini"}, el("span",{},ACC[acc.status] || acc.status),
      acc.stale ? el("span",{class:"c-warn"},"集成分支有新改动，需要重新验收") : ""));
    if(acc.progress?.running){
      const STEP={tests:"跑测试",commands:"跑验收命令",contract:"校验契约",changes:"汇总改动",manager:"Manager 逐条对照",report:"生成报告"};
      card.append(el("div",{class:"hint"},"Manager 验收进行中："+(STEP[acc.progress.step] || "准备中")));
    } else if(busy("acceptance")){
      card.append(el("div",{class:"hint"},"Manager 验收进行中…"));
    } else if(acc.needs_reverify){
      card.append(el("div",{class:"row",style:"margin-top:6px"},
        el("button",{class:"btn",disabled:busy()?"":null,onclick:()=>start("reverify",{project:p.id}),
          title:"测试证据过期或缺失：重跑验证任务，生成一份带当前版本号的报告"},"重新验证"),
        el("span",{class:"hint"},"测试证据过期，验收无法自动开始；重新验证后会自动验收。")));
    } else {
      card.append(el("div",{class:"hint"},"任务已全部完成，Manager 验收将自动进行，不用你点；结果出来后直接在这里人工验收。"));
    }
    box.append(card);
    return;
  }
  if(!((acc.status === "AWAITING_HUMAN" || acc.status === "GAPS") && !acc.stale)) return;
  const running = busy();
  const card = el("div",{class:"card"}, el("h3",{},"整体验收"),
    el("div",{class:"mini"}, el("span",{},ACC[acc.status] || acc.status)));
  const m = acc.manager?.payload;
  if(m)
    card.append(el("div",{class:"mini"}, el("span",{},`测试 ${m.tests_passed?"通过":"未通过"}`), m.manager_model_ok? "" : el("span",{class:"c-warn"},"Manager 模型没有响应，只有程序检查结果")));
  const modelDown = m?.manager_model_ok === false;
  const rejDown = downReason(["manager", "architect"]);
  if(acc.check_results?.length) card.append(flowAccCheckResults(acc));
  if(m?.criteria?.length){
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
  }
  if(acc.status === "GAPS" && m?.follow_ups?.length)
    card.append(el("div",{class:"problems"}, m.follow_ups.map(f=>el("li",{},f.slice(0,300)))));
  const note = el("textarea",{id:"flowaccnote"});
  note.value = localStorage.getItem("aidt.accnote."+p.id) || "";
  note.oninput = () => localStorage.setItem("aidt.accnote."+p.id, note.value);
  card.append(el("label",{},"你的验收意见"), note,
    el("div",{class:"row",style:"margin-top:8px"},
      el("button",{class:"btn primary",disabled:(running||modelDown)?"":null,
        title: modelDown ? "Manager 模型没有响应：先充值或更换 Manager 模型，再重新做 Manager 验收" : "",
        onclick:()=>{
        const force = acc.status==="GAPS";
        if(force && !confirm("Manager 发现了缺口，仍然验收通过？")) return;
        start("accept",{project:p.id,note:note.value,force}); }},"验收通过"),
      el("button",{class:"btn danger",disabled:(running||rejDown)?"":null,
        title: rejDown || "",
        onclick:()=>{
        if(note.value.trim().length<2){ toast("请先写下哪里不对"); return; }
        if(confirm("打回并让 Manager 和 Architect 规划新任务？")) start("reject",{project:p.id,note:note.value,replan:true}); }},"打回并生成新任务")));
  box.append(card);
}

// ---------- add project
$("pick").onclick = async () => { try { const d=await api("/api/pick-folder",{}); if(d.path){ $("npath").value=d.path;
  if(!$("nid").value) $("nid").value=d.path.split("/").pop().toLowerCase().replace(/[^a-z0-9._-]+/g,"-"); } } catch(e){ toast(e.message); } };
$("add").onclick = async () => {
  const job = await start("project_add",{path:$("npath").value.trim(), id:$("nid").value.trim(), branch:$("nbranch").value.trim()||"main"});
  if(job){ current=$("nid").value.trim(); localStorage.setItem("aidt.project",current); $("npath").value=""; $("nid").value=""; if($("projMask")) $("projMask").hidden = true; }
};

// ---------- jobs
async function start(kind, args={}){
  try { const j = await api("/api/jobs",{kind,args}); selectJob(j.id); await loadJobs(); return j; }
  catch(e){ toast(e.message); return null; }
}
// Rich-style tracebacks arrive as plain text with box-drawing frames
// (│ ❱ └──) around every line. Render them as a real code block instead
// of echoing the frame: frame-only lines are dropped, leading/trailing
// box chars are stripped, line numbers sit right-aligned in grey, the
// failing source line (❱) and the final exception line get a light-red
// highlight, and the exception line is bold as the conclusion.
const BOX_CHARS = "│┃┆┊║├└╰╭╮╯╰─━┄┅┈┉┊┋┌┐┘┤┬┴┼═║╒╓╕╖╘╙╛╜╞╟╡╢╤╥╦╧╨╩╪╫╬";
function codeBlock(text){
  const raw = String(text || "").split("\n");
  const rows = [];
  for(const ln of raw){
    // One frame char + one space at the front (Rich prints "│ <content>");
    // then an optional ❱ error marker; trailing frame the same way.
    // Plain lines have no frame char, so their indentation is untouched.
    let stripped = ln.replace(new RegExp(`^[${BOX_CHARS}]+ ?`), "")
      .replace(/^❱ ?/, "")
      .replace(new RegExp(`\\s*[${BOX_CHARS}]+\\s*$`), "");
    if(ln.trim() && !stripped){
      continue;  // pure-frame line (╭─…─╮, │, ╰─…─╯): drop it entirely
    }
    rows.push({text: stripped,
      err: new RegExp(`^[${BOX_CHARS}\\s]*❱`).test(ln)});
  }
  while(rows.length && !rows[rows.length - 1].text) rows.pop();
  const box = el("div",{class:"codeblock"});
  const errRe = /\b\w*(Error|Exception|Warning)\b\s*:/;
  let concl = -1;
  for(let i = rows.length - 1; i >= 0; i--){
    if(rows[i].text && errRe.test(rows[i].text)){ concl = i; break; }
  }
  rows.forEach((r, i)=>{
    const row = el("div",{class:"cb-row" + (r.err ? " err" : "") + (i === concl ? " concl" : "")});
    row.append(el("span",{class:"cb-no"}, String(i + 1)),
      el("span",{class:"cb-tx"}, r.text || " "));
    box.append(row);
  });
  return box;
}
// Fingerprint for grouping repeated errors: namespace + code + the label with
// volatile parts (paths, hex ids, numbers) stripped, so the same failure
// recurring across runs/tasks collapses into one row. failed_jobs and log
// errors live in different code namespaces and never merge with each other.
function errNormLabel(label){
  return (label || "")
    .replace(/[\w.@-]*(?:[\\/][\w.@-]+)+/g, "#路径")
    .replace(/\b[0-9a-fA-F]{8,}\b/g, "#")
    .replace(/\b\d+\b/g, "#")
    .replace(/\s+/g, " ")
    .trim();
}
function errFingerprint(r){
  return (r.ns || "") + "|" + r.code + "|" + errNormLabel(r.label);
}
// Group rows by fingerprint: the same error repeating only takes one entry,
// however often it occurred. Returns [[fingerprint, rows], ...] in first-seen
// order (callers feed newest-first rows, so group order is newest-first too).
function groupErrRows(rows){
  const groups=[]; const byFp=new Map();
  for(const r of rows){
    const fp = errFingerprint(r);
    if(!byFp.has(fp)){ const g=[]; byFp.set(fp,g); groups.push([fp,g]); }
    byFp.get(fp).push(r);
  }
  return groups;
}
// Plain-text form of a row's label for one-line summaries (the run view's
// error card shows the label with its exit code appended).
function errLabelText(r){
  return r.label + (r.exitCode != null ? " · 退出码 " + r.exitCode : "");
}
// The run-view summary leads with the actionable bits (HTTP status, error
// code) instead of the model name the raw message starts with: a 403 /
// account_overdue used to sit past the ellipsis (UI review P1).
function errHeadText(r){
  const raw = String(r.label || "");
  const codes = [];
  for(const m of raw.matchAll(/\[(\d{3})\]/g)) codes.push(m[1]);
  for(const m of raw.matchAll(/"(?:code|type)"\s*:\s*"([\w.\-]+)"/g)) codes.push(m[1]);
  if(!codes.length && r.exitCode != null) codes.push("退出码 " + r.exitCode);
  const uniq = [...new Set(codes)];
  const head = raw.replace(/\s+/g, " ").slice(0, 120);
  return (uniq.length ? uniq.join(" · ") + " — " : "") + head + (raw.length > 120 ? "…" : "");
}
async function loadErrors(){
  let d; try { d = await api("/api/errors"); } catch(e){ return; }
  const rows=[...(d.failed_jobs||[]).map(j=>({
      ns: "job",
      run: j.id || "",
      ts: j.finished ? new Date(j.finished * 1000).toISOString() : "",
      code: j.error?.code || "JOB_FAIL",
      warn: false,
      proj: j.project || "",
      label:`${j.label}失败`,
      exitCode: j.exit_code,
      detail:(j.error?.hint?j.error.hint+"\n\n":"")+(j.tail||[]).join("\n")})),
    ...(d.errors||[]).map(e=>({
      ns: "log",
      run: e.run_id || "",
      ts: e.ts || "",
      code: e.level || "ERROR",
      warn: e.level === "WARN" || e.level === "WARNING",
      proj: e.logger || "",
      label: e.message,
      detail:e.run_id?"运行 "+e.run_id:""}))];
  // Group by fingerprint first: the same error repeating only takes one row,
  // however often it occurred. The display cap counts groups, not rows.
  const groups = groupErrRows(rows);
  lastErrSig = groups.map(([fp, rs]) => fp + "×" + rs.length).join("|");
  const errDismissed = lastErrSig && localStorage.getItem("aidt.errDismissed") === lastErrSig;
  $("errCard").hidden = !rows.length || !!errDismissed;
  $("errDismiss").onclick = () => { localStorage.setItem("aidt.errDismissed", lastErrSig); $("errCard").hidden = true; };
  // Run view keeps only a one-line summary (v10.25: the issues page no
  // longer carries the full grouped list; per-task errors live on the
  // board's task rows). The first screen stays free for starting work.
  const box=$("errList");
  box.innerHTML="";
  const nErr = rows.filter(r => !r.warn).length, nWarn = rows.length - nErr;
  const parts = [];
  if(nErr) parts.push(`${nErr} 个错误`);
  if(nWarn) parts.push(`${nWarn} 条警告`);
  // One row: counts and the newest entry share the card's second line, and
  // the full grouped list opens behind 查看全部 (UI review R-1).
  box.append(el("div",{class:"err-summary"},
    el("span",{}, parts.join(" · ")),
    rows[0] ? el("span",{class:"err-latest",title:errLabelText(rows[0])}, "最近：" + errHeadText(rows[0])) : ""));
  const groupsBox = el("div",{class:"col err-groups",hidden:""});
  for(const [fp, rs] of groups.slice(0, 20)){
    const r = rs[0];
    groupsBox.append(el("div",{class:"err-row"},
      el("span",{class:"mono mute"},(r.ts||"").slice(5,16)),
      el("span",{class:r.warn?"c-warn":"c-err"}, r.warn?"警告":"错误"),
      el("span",{class:"err-txt",title:r.label}, errHeadText(r)),
      rs.length>1 ? el("span",{class:"mute"},"×"+rs.length) : ""));
  }
  box.append(groupsBox);
  const more=$("errMore");
  if(more && !more.dataset.bound){
    more.dataset.bound="1";
    more.onclick=()=>{ const open = groupsBox.hidden; groupsBox.hidden = !open;
      more.textContent = open ? "收起 ‹" : "查看全部 ›"; more.setAttribute("aria-expanded", String(open)); };
  }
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
  renderAll();
  loadErrors();
  if(jobId === null && jobsCache.length){ jobId = jobsCache[0].id; openJobId = jobId; }
}
const jobBuf = new Map();  // job id -> {lines: [], next: 0}
let openJobId = null;
function bufFor(id){ let b = jobBuf.get(id); if(!b){ b = {lines: [], next: 0}; jobBuf.set(id, b); } return b; }
function selectJob(id){ jobId=id; openJobId=id; pollLog(); loadJobs(); }
/* The records/log panel is gone (kept the page to status + steps only); this
   poll now only tracks the latest job so the view refreshes when it finishes. */
async function pollLog(){
  if(!jobId) return;
  const buf = bufFor(jobId);
  let j; try { j = await api(`/api/jobs/${jobId}?since=${buf.next}`); } catch(e){ return; }
  if(j.lines.length){ buf.lines.push(...j.lines); if(buf.lines.length > 2000) buf.lines.splice(0, buf.lines.length - 2000); }
  buf.next = j.next; since = j.next;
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
function fmtUsd(v){ return AIDT.fmt.usd(v); }
// The one absolute date format used app-wide: MM/DD HH:MM (relative wording
// covers the last 24 h; anything older renders through this helper).
function fmtMDHM(iso){
  return AIDT.fmt.mdhm(iso);
}
function relAgo(iso){
  if(!iso) return "";
  const s = Math.max(0, (Date.now() - new Date(iso)) / 1000);
  if(s < 45) return "刚刚";
  if(s < 3600) return `${Math.max(1, Math.floor(s/60))} 分钟前`;
  if(s < 86400) return `${Math.floor(s/3600)} 小时前`;
  return fmtMDHM(iso);
}
// Flow cards show the short model name — the part after the last "/"
// (agnes/agnes-3.0-flash -> agnes-3.0-flash). The full string stays one
// hover away: both render sites put it in the element's title.
function shortModel(m){ m = m || ""; const i = m.lastIndexOf("/"); return i >= 0 ? m.slice(i + 1) : m; }
function fmtTok(n){ if(n == null) return ""; return n >= 1000 ? (n/1000).toFixed(n >= 10000 ? 0 : 1) + "k" : String(n); }
// The 本轮/累计 token line: too minor for the flow cards themselves, so it
// lives in the role detail panel instead (syncInspector). Text and figures
// are exactly what the cards used to show.
function usageLineText(info){
  const u = info.usage;
  if(!u) return "";
  let run;
  if((u.run_unmetered || 0) > 0 && !u.run_tokens) run = "本轮 未计量";
  else if(u.run_cost_usd != null) run = "本轮 " + fmtUsd(u.run_cost_usd);
  else if(u.run_tokens) run = "本轮 " + fmtTok(u.run_tokens) + " 令牌";
  else run = "本轮 —";
  if(!(u.total_tokens || 0) && u.total_unmetered)
    return run + ` · 累计 未计量（${u.total_unmetered} 次）`;
  let txt = run + " · 累计 " + fmtTok(u.total_tokens || 0) + " 令牌";
  if(u.total_unmetered) txt += `（含未计量 ${u.total_unmetered} 次）`;
  return txt;
}
function acceptanceWaiting(){
  const p = (ov.projects || []).find(x => x.id === current);
  const a = p && p.acceptance;
  return !!(a && (a.status === "AWAITING_HUMAN" || a.status === "GAPS") && !a.stale);
}
// ---------- provider availability (v10.22): a role whose vendor is down
// cannot run. The board greys its card and the actions that need that role
// disable themselves; the probes reuse /api/router-status (the same endpoint
// the settings page uses) and are throttled — the server caches probe
// failures for 2s and successes for 20s.
// v10.35: a transient (single, unconfirmed) probe failure does not grey
// the card — the settings page already retries the same way, and a slow
// local router would otherwise pin its roles grey while real calls still
// succeed. While any provider is transient the re-probe throttle drops to
// 5 s, so a vendor that really is down still greys within seconds.
let providerStatus = {};
let providerProbeAt = 0, providerProbeSet = "", providerTransient = false;
const PROBE_CN = {ok:"已连接", unreachable:"未连接", auth:"Key 被拒绝",
  no_key:"未设置 Key", error:"检测失败", unknown_provider:"厂商不存在"};
function providerOf(model){ return (model || "").split("/")[0] || ""; }
async function refreshProviderStatus(){
  const names = new Set();
  const cfg = flowData?.configured || {};
  for(const m of Object.values(cfg)) if(providerOf(m)) names.add(providerOf(m));
  for(const d of flowData?.developers || []) if(providerOf(d.model)) names.add(providerOf(d.model));
  const key = [...names].sort().join(",");
  const now = Date.now();
  if(key === providerProbeSet && now - providerProbeAt < (providerTransient ? 5000 : 30000)) return;
  providerProbeSet = key; providerProbeAt = now;
  const next = {};
  await Promise.all([...names].map(async n => {
    try { const r = await api("/api/router-status?provider=" + encodeURIComponent(n));
      next[n] = {ok: r.status === "ok" || r.transient === true,
                 label: r.transient ? "连接不稳定" : (PROBE_CN[r.status] || "检测失败"),
                 transient: r.transient === true}; }
    catch(e){ next[n] = {ok: false, label: "检测失败"}; }
  }));
  providerTransient = Object.values(next).some(v => v.transient);
  providerStatus = next;
  if(flowData){
    // renderEdges can throw on odd flow data (fixed: last_at is an ISO
    // string, not epoch seconds); the button states below must update
    // even when the edge redraw fails, so never let it swallow renderAll.
    try{ renderFlow(flowData); }catch(e){ console.error(e); }
    renderAll(true);
  }
}
// Availability of one role's primary-model vendor. No model configured, or
// the probe has not answered yet, fails open — the config checks flag a
// missing model separately, and nothing greys out on first paint.
function roleAvail(role){
  const model = (flowData?.configured || {})[role] || "";
  const prov = providerOf(model);
  if(!prov) return {ok: true, provider: "", label: ""};
  const st = providerStatus[prov];
  if(!st) return {ok: true, provider: prov, label: ""};
  return {ok: st.ok, provider: prov, label: st.label};
}
function devAvail(dev){
  const prov = providerOf(dev?.model || "");
  if(!prov) return {ok: true, provider: "", label: ""};
  const st = providerStatus[prov];
  if(!st) return {ok: true, provider: prov, label: ""};
  return {ok: st.ok, provider: prov, label: st.label};
}
function downReason(roles){
  const CN = {manager:"Manager", architect:"Architect", reviewer:"审核"};
  for(const r of roles){ const a = roleAvail(r);
    if(!a.ok) return `${CN[r] || r} 不可用：${a.provider} ${a.label}`; }
  return "";
}
// Grey the card and show why, or clear it. The note heads the error group
// (v10.47, Fable 2-2/2-3) so state and error read together, and it is amber,
// not red: a config/offline state is not a run error; red is reserved for
// errors.
function paintUnavail(box, av){
  box.classList.toggle("unavail", !av.ok);
  let note = box.querySelector(".unavail-note");
  if(!av.ok){
    if(!note){ note = el("div",{class:"meta unavail-note"});
      errorGroup(box).prepend(note); }
    note.textContent = `不可用：${av.provider} ${av.label}`;
  } else if(note){ note.remove(); clearErrorGroup(box); }
}
// v10.47, Fable 2-2: the error block groups under the identity block (after
// .task, or after .exec/.model when the card has no task row), so the
// summary, its suggested action and any unavailability note share one
// visual group instead of scattering across the card. An empty group is
// removed, never left behind.
function errorGroup(box){
  let g = box.querySelector(".err-group");
  if(!g){
    g = el("div",{class:"err-group"});
    const anchor = box.querySelector(".task") || box.querySelector(".exec") || box.querySelector(".model");
    anchor ? anchor.after(g) : box.append(g);
  }
  return g;
}
function clearErrorGroup(box){
  const g = box.querySelector(".err-group");
  if(g && !g.children.length) g.remove();
}
// The last model call failed: show the humanised one-liner (and the next
// action) under the model line, so a dead role does not read as idle
// (v10.43). The full raw error stays in the inspector's call list.
function paintError(box, info){
  const sum = (!info.thinking && info.last_done?.error_summary) || null;
  const host = errorGroup(box);
  let line = host.querySelector(".err-line");
  let act = host.querySelector(".err-action");
  if(sum){
    if(!line){ line = el("div",{class:"meta err-line"}); host.append(line); }
    line.textContent = sum.summary;
    line.title = sum.summary;
    if(sum.action){
      // v10.47, Fable 2-2: the suggested action reads as dark body text
      // with a "建议：" prefix, not as another grey meta line.
      if(!act){ act = el("div",{class:"meta err-action"}); host.append(act); }
      act.textContent = "建议：" + sum.action;
      act.title = "建议：" + sum.action;
    } else if(act) act.remove();
  } else { line?.remove(); act?.remove(); }
  clearErrorGroup(box);
}
function paintLastDone(box, info){
  const ld = box.querySelector(".lastdone");
  if(!ld) return;
  const done = info.last_done;
  if(done && !info.thinking){
    const d = new Date(done.finished_at), now = new Date();
    const sameDay = d.getFullYear() === now.getFullYear()
      && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
    const when = sameDay
      ? d.toLocaleTimeString("zh-CN",{hour12:false, hour:"2-digit", minute:"2-digit"})
      : fmtMDHM(done.finished_at);
    const what = done.task_title || (done.task_id ? "任务 " + done.task_id.split(":").pop() : "");
    const dur = done.duration_ms != null ? flowSecs(Math.round(done.duration_ms/1000)) : "";
    // Fixed first line "time · duration"; the task title gets its own line
    // below it (omitted when there is none).
    const l1 = el("div",{class:"ld-when"}, `上次 ${when}${dur ? " · 用时 " + dur : ""}`);
    ld.replaceChildren(l1, ...(what ? [el("div",{class:"ld-task"}, what)] : []));
    ld.title = `上次 ${when}${what ? " · " + what : ""}${dur ? " · 用时 " + dur : ""}`;
  } else { ld.replaceChildren(); ld.title = ""; }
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
  const blockedRoles = blockedStageRoles(d);
  for(const r of ["manager","architect","reviewer"]){
    const info = d.roles[r] || {}, box = $("ag-"+r);
    if(!box) continue;
    flashOnChange(box, r, info.thinking ? "run" : info.last_done ? "done" : "idle");
    box.classList.toggle("thinking", !!info.thinking);
    // A task stuck at this role marks the card (v10.24): the red border
    // comes from .agent.blocked, the capsule from .agent.blocked .state.
    const isBlocked = blockedRoles.has(r);
    box.classList.toggle("blocked", isBlocked);
    box.classList.toggle("done", !info.thinking && !!info.last_done);
    const waiting = !info.thinking && ((r === "manager" && !!draftState) ||
                                       (r === "reviewer" && acceptanceWaiting()));
    box.classList.toggle("waiting", waiting);
    // A failed last call is its own state: without it the card read "空闲"
    // after a Manager 403 and the error was invisible on the run page
    // (v10.43). Blocked (a task stuck at this stage) still wins the capsule.
    const isErr = !info.thinking && info.last_done &&
      (info.last_done.status === "FAILED" || info.last_done.status === "ERROR");
    box.classList.toggle("errored", !!isErr);
    const state = info.thinking ? `工作中 ${flowSecs(info.elapsed_s)}${info.retries ? ` · 已重试 ${info.retries} 次` : ""}` : isBlocked ? "阻塞" : isErr ? "失败" : waiting ? "等我处理" : "空闲";
    const av = roleAvail(r);
    const shown = (!av.ok && (state === "空闲" || state === "等我处理")) ? "不可用" : state;
    const st = box.querySelector(".state");
    if(st.textContent !== shown){ st.textContent = shown; st.title = av.ok ? state : `不可用：${av.provider} ${av.label}`; }
    const m = box.querySelector(".model");
    if(m){ const mTxt = shortModel(info.model || "");
      if(m.textContent !== mTxt){ m.textContent = mTxt; m.title = info.model || ""; } }
    const ex = box.querySelector(".exec");
    if(ex){  // reasoning effort gets its own line, same as Developer cards:
             // sharing the model line truncated both ("agnes-2.5-flash · med…")
      const eff = (d.effort || {})[r] || "";
      const effTxt = eff ? "推理强度 " + eff : "";
      if(ex.textContent !== effTxt){ ex.textContent = effTxt; ex.title = effTxt; } }
    const t = box.querySelector(".task");
    // Idle cards used to say 空闲 (state line) and 当前没有任务 (task line) —
    // the same fact twice. The task line now only appears when it adds
    // information: working, or waiting on the user.
    t.textContent = info.thinking ? (info.activity || info.task_title || (info.task_id ? "任务 " + info.task_id : (r==="manager"||r==="architect" ? "规划 / 验收" : "进行中")))
      : waiting ? (r === "manager" ? "计划草稿待你批准" : "整体验收待你处理") : "";
    t.title = t.textContent;
    paintLastDone(box, info);
    paintError(box, info);
    paintUnavail(box, av);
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
        el("div",{class:"top-row"}, el("div",{class:"name"}), el("div",{class:"state"})),
        el("div",{class:"meta mono model"}), el("div",{class:"meta exec"}),
        el("div",{class:"meta task"}),
        el("div",{class:"meta lastdone"})));
      return box;
    }));
  }
  const blockedRoles = blockedStageRoles(d);
  for(const dev of roster){
    const box = $("ag-"+dev.id); if(!box) continue;
    flashOnChange(box, dev.id, dev.thinking ? "run" : dev.last_done ? "done" : "idle");
    box.classList.toggle("thinking", !!dev.thinking);
    // Same blocked marking as the role cards above (v10.24).
    const devBlocked = blockedRoles.has(dev.id);
    box.classList.toggle("blocked", devBlocked);
    box.classList.toggle("done", !dev.thinking && !!dev.last_done);
    const name = box.querySelector(".name");
    const nsig = (dev.name || "") + "|" + dev.id;
    if(box.dataset.nsig !== nsig){ box.dataset.nsig = nsig;
      name.replaceChildren(roleIcon("developer", devLetter(dev.id)), document.createTextNode(dev.name || ("开发 " + dev.id)),
        ...(dev.name ? [el("small",{},"Developer"), el("span",{class:"devid"}, dev.id)] : []));
      name.title = dev.id; }
    const st = box.querySelector(".state");
    const devErr = !dev.thinking && dev.last_done &&
      (dev.last_done.status === "FAILED" || dev.last_done.status === "ERROR");
    box.classList.toggle("errored", !!devErr);
    const state = dev.thinking ? `工作中 ${flowSecs(dev.elapsed_s)}${dev.retries ? ` · 已重试 ${dev.retries} 次` : ""}` : devBlocked ? "阻塞" : devErr ? "失败" : "空闲";
    const dav = devAvail(dev);
    const dshown = (!dav.ok && state === "空闲") ? "不可用" : state;
    if(st.textContent !== dshown){ st.textContent = dshown; st.title = dav.ok ? state : `不可用：${dav.provider} ${dav.label}`; }
    const m = box.querySelector(".model");
    const mText = shortModel(dev.model || "");
    if(m.textContent !== mText){ m.textContent = mText;
      m.title = (dev.model || "") + (dev.provider ? " · " + dev.provider : ""); }
    const ex = box.querySelector(".exec");
    if(ex){  // executor + reasoning get their own line: sharing the model line
             // truncated both ("cbai/deepseek… · opencod…") at card width
      const parts = [];
      if(dev.executor && dev.executor !== "llm") parts.push("执行器 " + dev.executor);
      if(dev.reasoning) parts.push("推理强度 " + dev.reasoning);
      const exText = parts.join(" · ");
      if(ex.textContent !== exText){ ex.textContent = exText; ex.title = exText; } }
    const t = box.querySelector(".task");
    const tText = dev.thinking ? (dev.task_title || (dev.task_id ? "任务 " + dev.task_id : "进行中")) : "";
    if(t.textContent !== tText){ t.textContent = tText; t.title = tText; }
    paintLastDone(box, dev);
    paintError(box, dev);
    paintUnavail(box, dav);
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
      // The label sits in the middle of the free gap and keeps 8px clear of
      // the cards above/below (UI review R-6) instead of hugging a corner.
      const gapTop = z.b + 8, gapBot = nz.t - 8;
      const ly = Math.min(Math.max(yc - 6, gapTop), Math.max(gapTop, gapBot));
      return {d:`M${a.l-pad},${yc} L${x2},${yc} L${x2},${z.b+2}`,
              lx:(a.l + x2)/2, ly, anchor:"middle"};
    }
    const y = Math.max(a.b, z.b) + 22, x1 = a.cx - 10, x2 = z.cx + 10;
    return {d:`M${x1},${a.b+2} Q${(x1+x2)/2},${y} ${x2},${z.b+2}`, lx:(x1+x2)/2, ly:y+2, anchor:"middle"};
  }
  if(kind === "return"){
    // The return line must clear every card, not just its two endpoints:
    // the Developer column stacks two cards, so the manager/reviewer
    // bottoms sit above developer-b and the old +42 run cut straight
    // through its card. The 2x2 layout the old non-wide branch was drawn
    // for is gone (the four-column layout never reflows), so both branches
    // route below the tallest column now; the +42 still fits the flow's
    // 60px bottom padding, label included.
    const cards = [...flow.querySelectorAll(".agent")];
    const floorY = cards.length
      ? Math.max(...cards.map(b => b.getBoundingClientRect().bottom - fr.top)) + 42
      : Math.max(a.b, z.b) + 42;
    return {d:`M${a.cx},${a.b+2} L${a.cx},${floorY} L${z.cx},${floorY} L${z.cx},${z.b+2}`,
            lx:(a.cx+z.cx)/2, ly:floorY+15, anchor:"middle"};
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
const LABEL_PAD_X = 4, LABEL_H = 15;
// Box occupied by a label whose anchor point sits at (x, y): the backdrop
// plate behind the text (see renderEdges).
function labelBoxAt(x, y, anchor, w){
  const bx = anchor === "start" ? x - LABEL_PAD_X
           : anchor === "end" ? x - w - LABEL_PAD_X
           : x - w / 2 - LABEL_PAD_X;
  return {l: bx, t: y - LABEL_H + 3.5, r: bx + w + LABEL_PAD_X * 2, b: y + 3.5};
}
// The geometry's label point usually lands in the gap between cards, but on
// tall real-world cards it can sit on top of a card's text — the label has a
// backing plate, yet still hides what is under it (e.g. the acceptance label
// over developer-b's model name). Sample points along the edge path, keeping
// the geometry's offset from the path, and take the first whose box clears
// every card. Card boxes are shrunk a few px for the test: grazing a card's
// padding is fine, covering its text is not. Returns null when every
// candidate overlaps, so the caller hides the label instead of covering
// card text (v10.42, Fable 4-2).
function pickLabelPoint(line, geo, w, cardRects){
  let L = 0, mid;
  try { L = line.getTotalLength(); mid = line.getPointAtLength(L / 2); }
  catch(err){ return null; }
  if(!L) return null;
  const ox = geo.lx - mid.x, oy = geo.ly - mid.y;
  const clear = (x, y) => {
    const b = labelBoxAt(x, y, geo.anchor, w), s = 4;
    return !cardRects.some(c => b.l < c.r - s && b.r > c.l + s && b.t < c.b - s && b.b > c.t + s);
  };
  for(const t of [0.5, 0.35, 0.65, 0.25, 0.75, 0.15, 0.85]){
    let p;
    try { p = line.getPointAtLength(L * t); } catch(err){ return null; }
    const x = p.x + ox, y = p.y + oy;
    if(clear(x, y)) return {x, y};
  }
  return null;
}
let lastEdgeSig = "";
function renderEdges(d){
  const flow = $("flow"), g = $("flowEdges"), defs = $("flowSvg").querySelector("defs");
  if(!flow.offsetWidth) return;  // tab hidden
  const anchors = ["ag-manager","ag-architect","ag-reviewer",
    ...[...flow.querySelectorAll(".agent")].map(b=>b.id)];
  const sig = JSON.stringify([d.edges.map(e=>[e.from,e.to,e.label,e.active,e.last_at]),
    (d.blocked||[]).map(b=>[b.id, b.stage_role]),
    anchors.map(id=>{ const b=$(id); return b ? [b.offsetLeft,b.offsetTop,b.offsetWidth,b.offsetHeight] : 0; })]);
  if(sig === lastEdgeSig) return;
  lastEdgeSig = sig;
  // Edges into or out of a blocked stage run red (v10.24): the strip says
  // which task, the diagram shows where it is stuck. A Developer edge is
  // drawn per card, so only the blocked Developer's own lines turn red
  // (except the lines to the reviewer, which are red for every Developer
  // when the reviewer is the blocked stage).
  const blockedRoles = blockedStageRoles(d);
  const edgeBlocked = (rk, dev) => {
    const [from, to] = rk.split(">");
    const a = from === "developer" && dev ? dev.id : from;
    const b = to === "developer" && dev ? dev.id : to;
    return blockedRoles.has(a) || blockedRoles.has(b);
  };
  g.innerHTML = ""; defs.innerHTML = "";
  const NS = "http://www.w3.org/2000/svg";
  const mk = (tag, attrs) => { const e=document.createElementNS(NS, tag); for(const [k,v] of Object.entries(attrs)) e.setAttribute(k,v); return e; };
  const devs = (d.developers && d.developers.length) ? d.developers : [{id:"developer", thinking:false}];
  const elId = role => role === "developer" ? null : "ag-"+role;
  const pendingLabels = [];  // drawn after all lines so labels sit on top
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
      // While a Developer is running, its return line from the Reviewer
      // reads as a fresh block on work already in progress, so the line
      // is not drawn until that Developer goes idle again.
      if(rk === "reviewer>developer" && dev && dev.thinking) continue;
      let active = e.active;
      if(dev && e.to === "developer" && dev.thinking) active = true;
      const geo = edgeGeom(fid, tid, kind, flow, nextId); if(!geo) continue;
      const isBlk = edgeBlocked(rk, dev);
      const color = isBlk ? "var(--err)" : active ? (EDGE_COLOR[rk]||"#2f5bea") : "var(--edge-idle)";
      const mid = "arrow-"+fid+"-"+tid;
      const marker = mk("marker",{id:mid, viewBox:"0 0 10 10", refX:"6", refY:"5", markerWidth:"3.2", markerHeight:"3.2", orient:"auto-start-reverse"});
      marker.append(mk("path",{d:"M0,0 L10,5 L0,10 z", fill:color})); defs.append(marker);
      const line = mk("path",{d:geo.d, class:"edge"+(active?" on":"")+(isBlk?" blocked":""), "marker-end":`url(#${mid})`, "data-edge":rk});
      line.style.stroke = color;
      const title = mk("title",{}); title.textContent = `${e.label}${e.last_at?" · 上次 "+fmtMDHM(e.last_at):""}`; line.append(title);
      g.append(line);
      if(labelled) continue;
      if(geo.hideNarrow && flow.offsetWidth < 320) continue;
      labelled = true;
      pendingLabels.push({geo, e, rk, line, blocked: isBlk});
    }
  }
  // Card boxes in flow coordinates, for label placement (pickLabelPoint).
  const fr = flow.getBoundingClientRect();
  const cardRects = [...flow.querySelectorAll(".agent")].map(b => {
    const r = b.getBoundingClientRect();
    return {l: r.left - fr.left, t: r.top - fr.top, r: r.right - fr.left, b: r.bottom - fr.top};
  });
  for(const {geo, e, rk, line, blocked: isBlk} of pendingLabels){
    const txt = mk("text",{"text-anchor":geo.anchor, class:"elabel"+(e.active?" on":"")});
    if(isBlk) txt.style.fill = "var(--err)";
    else if(e.active) txt.style.fill = EDGE_COLOR[rk]||"#2f5bea";
    // Label text is just the handoff name now: the old "+ relAgo date"
    // suffix made labels wider than the inter-card gap, so even with the
    // backing plate they landed on card text. The time lives in the line's
    // <title> tooltip instead.
    txt.textContent = e.label;
    const grp = mk("g",{class:"elabel-g"});
    grp.append(txt);
    g.append(grp);
    // Backdrop sized to the rendered text: the label usually sits in the gap
    // between cards but is wider than the gap, so without a backing plate it
    // reads as cut by the neighbouring card edges. The anchor point itself is
    // chosen along the path so the plate does not cover a card's text.
    let w = 0;
    try { w = txt.getComputedTextLength(); } catch(err){}
    let lx = geo.lx, ly = geo.ly;
    if(w > 0 && line){
      const pt = pickLabelPoint(line, geo, w, cardRects);
      if(pt){ lx = pt.x; ly = pt.y; }
      // No clear spot anywhere along the line: hide the label instead of
      // drawing it over card text (v10.42, Fable 4-2). The name stays in
      // the line's <title> tooltip, so nothing is lost.
      else { grp.remove(); continue; }
    }
    txt.setAttribute("x", lx);
    txt.setAttribute("y", ly);
    if(w > 0){
      const box = labelBoxAt(lx, ly, geo.anchor, w);
      const rect = mk("rect",{x: box.l, y: box.t, width: w + LABEL_PAD_X * 2, height: LABEL_H, rx: 4, class:"elabel-bg"});
      rect.style.fill = "var(--card)";
      rect.style.stroke = "var(--line)";
      grp.insertBefore(rect, txt);
    }
  }
}
// Stage roles with a blocked task, from the flow payload (v10.24): the
// value is a role ("manager"/"architect"/"reviewer") or an exact Developer
// agent id ("developer-a"); a dependency wait has no role (null).
function blockedStageRoles(d){
  return new Set(((d && d.blocked) || []).map(b => b.stage_role).filter(Boolean));
}
// "去查看" (issues page) carries the first blocked task id (v10.24): the
// flow page lands on that task's stage card (v10.25 — the strip above the
// diagram is gone). A dependency wait has no stage card, so it only
// switches tabs. Consumed once; pollFlow re-renders every 1.5s, so a
// missed first render still lands within one cycle.
function highlightPendingFlowCard(d){
  if(!pendingFlowTask) return;
  const taskId = pendingFlowTask;
  pendingFlowTask = null;
  const entry = ((d && d.blocked) || []).find(b => b.id === taskId);
  const role = entry && entry.stage_role;
  if(!role) return;
  const card = $("ag-" + role);
  if(!card) return;
  card.scrollIntoView({behavior:"smooth", block:"nearest"});
  card.classList.add("flash-blocked");
  setTimeout(()=>card.classList.remove("flash-blocked"), 1700);
}
function renderFlow(d){ if(!d) return; flowData = d; $("flowLoad")?.remove(); renderAgents(d); highlightPendingFlowCard(d); renderEdges(d); syncInspector(false); updateTopStat();
  refreshProviderStatus();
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
function openInspector(key){
  inspectKey=key; inspectSig=""; $("inspectorCard").hidden=false; syncInspector(true);
  // The panel lives at the bottom of the flow card: bring the card to the
  // top so the panel is guaranteed visible without hunting for it.
  requestAnimationFrame(()=>$("flowCard")?.scrollIntoView({behavior:"smooth", block:"start"}));
}
function closeInspector(){
  inspectKey=null; $("inspectorCard").hidden=true;
  document.querySelectorAll("#flow .agent.sel").forEach(b=>b.classList.remove("sel"));
}
function syncInspector(force){
  if(!inspectKey) return;
  const found=agentInfo(inspectKey); if(!found) return;
  const {info, role, name}=found;
  const sig=[info.thinking?"1":"0", info.task_id||"", info.last_done?.task_id||"", info.last_done?.status||"",
    info.last_done?.error_summary?.summary||"", info.retries||0,
    info.usage?.run_tokens||0, info.usage?.total_tokens||0, info.usage?.total_unmetered||0].join("|");
  document.querySelectorAll("#flow .agent").forEach(b=>b.classList.toggle("sel", b.id==="ag-"+inspectKey));
  if(!force && sig===inspectSig) return;
  inspectSig=sig;
  const dispName = role==="developer" ? (name||inspectKey) : (AIDT.label("role",role).split(" ")[0]||role);
  const head=$("inspHead"); head.innerHTML="";
  head.append(roleIcon(role, role==="developer" ? devLetter(inspectKey) : null), el("b",{},dispName),
    el("span",{class:"hint"},role==="developer"
      ? (AIDT.label("role","developer")+" · "+inspectKey)
      : AIDT.label("role", role)),
    el("button",{class:"btn btn-sm x",onclick:closeInspector},"关闭"));
  const body=$("inspBody"); body.innerHTML="";
  const cardState = info.thinking ? `工作中 ${flowSecs(info.elapsed_s||0)}${info.retries ? ` · 已重试 ${info.retries} 次` : ""}`
    : (info.last_done && (info.last_done.status==="FAILED" || info.last_done.status==="ERROR")) ? "失败"
    : info.last_done ? "空闲" : "空闲";
  const meta=el("div",{class:"insp-meta"});
  const kv=(k,v)=>{ meta.append(el("div",{},el("span",{class:"insp-k"},k),el("span",{class:"insp-v"},v))); };
  kv("状态", cardState);
  if(info.last_done?.error_summary && !info.thinking){
    const es = info.last_done.error_summary;
    kv("失败原因", el("span",{class:"insp-err"},es.summary));
    if(es.action) kv("建议", es.action);
  }
  if(info.model) kv("模型", el("span",{class:"mono"},info.model+(info.executor&&info.executor!=="llm"?" · "+info.executor:"")));
  if(info.thinking && (info.task_title||info.task_id)) kv("当前任务", info.task_title||info.task_id);
  if(info.last_done){ const dn=info.last_done;
    // An empty title used to leave a dangling separator ("上次任务： · 用时 18 秒").
    const what = dn.task_title || (dn.task_id ? "任务 "+String(dn.task_id).split(":").pop() : "—");
    kv("上次任务", what+(dn.duration_ms!=null?` · 用时 ${flowSecs(Math.round(dn.duration_ms/1000))}`:"")); }
  const usageTxt = usageLineText(info);
  if(usageTxt) kv("用量", usageTxt);
  const tid = info.thinking ? info.task_id : info.last_done?.task_id;
  if(tid) kv("任务", el("button",{class:"btn btn-sm",onclick:()=>openTaskOnBoard(tid)},"在看板查看此任务"));
  body.append(meta);
  const listBox=el("div",{});
  body.append(el("h4",{style:"margin:10px 0 6px;font-size:var(--text-base)"},"最近调用",
    el("span",{class:"insp-hint"},"　点击一行展开全文")), listBox);
  loadCalls(inspectKey, listBox);
}
async function loadCalls(key, box){
  box.innerHTML=""; box.append(el("div",{class:"hint"},"加载中…"));
  try{
    const d=await api("/api/calls?project="+encodeURIComponent(current||""));
    const rows=(d.calls||[]).filter(c=>c.role===key).slice(0,8);
    box.innerHTML="";
    if(!rows.length){ box.append(el("div",{class:"hint"},"暂无用量记录")); return; }
    for(const c of rows) box.append(callRow(c));
  }catch(e){ box.innerHTML="";
    box.append(el("div",{class:"callerr"},
      el("span",{class:"callerr-ic"},"⚠"),
      el("span",{},"用量日志加载失败"),
      el("button",{class:"btn btn-sm",onclick:()=>loadCalls(key, box)},"重试"))); }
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
      (c.input_tokens||0) === 0 && (c.output_tokens||0) === 0
        ? el("span",{class:"tm",title:"执行器没有上报这次调用的用量"},"未计量")
        : el("span",{class:"tm"},`入 ${c.input_tokens||0} / 出 ${c.output_tokens||0}`),
      c.cost_usd!=null ? el("span",{class:"tm"},fmtUsd(c.cost_usd)) : ""),
    // A failed call leads with the human-readable one-liner (v10.43);
    // the raw output is one click away, as before.
    failed && c.error_summary ? el("div",{class:"pv",style:"color:var(--err)"}, c.error_summary.summary)
      : (c.output_preview ? el("div",{class:"pv"},c.output_preview) : ""));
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
// Instance letter for badges: developer-a -> "A", developer-b -> "B".
// A bare "developer" (aggregate fallback roster) has no instance.
function devLetter(id){
  const m = /^developer-([a-z])$/i.exec(id || "");
  return m ? m[1].toUpperCase() : null;
}
function roleIcon(role, letter){
  const s = el("span",{class:"role-ic "+role});
  s.innerHTML = ROLE_ICONS[role] || "";
  // The letter renders via CSS attr(), not a text node: a text "A" before
  // "开发 developer-a" would pollute the card name's innerText.
  if(letter) s.append(el("span",{class:"role-letter","aria-hidden":"true","data-letter":letter}));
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
// ---------- rail collapse: icon bar under ~1100px, manual choice wins
const railEl = $("rail");
function applyRail(){
  if(!railEl) return;
  const manual = localStorage.getItem("aidt.rail");
  const mini = manual ? manual === "mini" : window.innerWidth < 1100;
  railEl.classList.toggle("mini", mini);
  const tg = $("railToggle");
  if(tg){ tg.classList.toggle("flip", mini); tg.title = mini ? "展开侧栏" : "折叠侧栏"; }
}
if($("railToggle")) $("railToggle").onclick = () => {
  const mini = !railEl.classList.contains("mini");
  localStorage.setItem("aidt.rail", mini ? "mini" : "full");
  applyRail();
};
window.addEventListener("resize", applyRail);
applyRail();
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
// four-role flow diagram (团队协作) and the numbered business controls stay untouched, and
// 运行历史 stays a secondary entry: it reads /api/jobs, exactly like this card.
let flowError = "", errorsState = {loaded:false, count:0, errs:0, warns:0, msg:""}, ovJobs = [], lastErrSig = "";
// Task id the issues page asked the flow page to land on (v10.24): applied
// once by highlightPendingFlowCard when the flow renders, then cleared.
let pendingFlowTask = null;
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
  updateStatusBar();
}
/* One-glance status bar under the top bar: current project, overall state,
   running count, pending-approval button and the cost estimate. Everything on
   it is derived from the same data the top stat and overview already load. */
function updateStatusBar(){
  const bar = $("statusBar"); if(!bar) return;
  const proj = (ov.projects||[]).find(x=>x.id===current);
  let n=0;
  if(flowData){ for(const info of Object.values(flowData.roles||{})) if(info.thinking) n++;
    for(const d of flowData.developers||[]) if(d.thinking) n++; }
  const counts = (proj && proj.counts) || {};
  const blocked = ((counts.BLOCKED||0) + (counts.FAILED||0)) > 0;
  // One status sentence for the whole app (run page card, issues queue and
  // this bar must not contradict each other): blocked > running > waiting
  // on the user (human decision, then the automatic Manager check) > idle.
  const anyHuman = (ov.projects||[]).some(p=>{ const a=p.acceptance||{};
    return (a.status==="AWAITING_HUMAN" || a.status==="GAPS") && !a.stale; });
  const anyMgr = (ov.projects||[]).some(p=>(p.acceptance||{}).status==="NEEDS_MANAGER_CHECK");
  // Roles whose last call failed but no task is BLOCKED/FAILED yet (the
  // scheduler may still retry): the bar used to say 空闲 over red-bordered
  // 失败 cards (UI review 图1). Name the count and jump to the first card.
  const failedCards = [];
  if(flowData){
    const isFailed = info => !info.thinking && info.last_done &&
      (info.last_done.status==="FAILED" || info.last_done.status==="ERROR");
    for(const [role,info] of Object.entries(flowData.roles||{}))
      if(isFailed(info)) failedCards.push("ag-"+role);
    for(const dev of flowData.developers||[])
      if(isFailed(dev)) failedCards.push("ag-"+dev.id);
  }
  const failedN = failedCards.length;
  const showFailed = failedN > 0 && !blocked && !n;
  $("sbDot").className = "dot" + (blocked || showFailed ? " sb-err" : n ? " sb-run" : "");
  $("sbState").textContent = blocked ? "有阻塞" : showFailed ? `${failedN} 个角色失败` : n ? (failedN ? `执行中 · ${failedN} 个角色失败` : "执行中")
    : anyHuman ? "等你验收" : anyMgr ? "待 Manager 验收" : "空闲";
  const sbItem = $("sbStateItem");
  if(sbItem){
    const canJump = failedN > 0 && !blocked;
    sbItem.classList.toggle("sb-clickable", canJump);
    sbItem.title = canJump ? "查看失败的角色" : "";
    sbItem.onclick = canJump ? () => { showTab("run");
      setTimeout(()=>document.getElementById(failedCards[0])?.scrollIntoView({behavior:"smooth", block:"center"}), 80); } : null;
  }
  // "运行中 0" next to "空闲" said the same thing twice; only show a count
  // when something is actually running.
  $("sbRun").hidden = n === 0;
  $("sbRun").textContent = `运行中 ${n}`;
  const slot = $("sbPending"); slot.innerHTML = "";
  const pending = (ov.projects||[]).filter(p=>{ const a=p.acceptance||{};
    return (a.status==="AWAITING_HUMAN" || a.status==="GAPS") && !a.stale; });
  if(pending.length){
    const b = el("button",{class:"btn btn-sm warn-btn"},`待你处理 ${pending.length}`);
    b.title = "有项目在等你验收";
    b.onclick = ()=>{ showTab("issues"); };
    slot.append(b);
  }
  const issBadge = $("issBadge");
  if(issBadge){ const nBlk = (ov.projects || []).reduce((a,p)=>{ const c=p.counts||{};
      return a + (((c.BLOCKED||0)+(c.FAILED||0)) > 0 ? 1 : 0); }, 0);
    const nIss = pending.length + nBlk;  // badge = items waiting on the user, not the error count
    issBadge.hidden = !nIss; issBadge.textContent = nIss; }
  const errEl = $("sbErr");
  // v10.25: the issues page no longer carries the error list, so the
  // status-bar error count lands on the run view's error card instead.
  const jumpToErrors = ()=>{ showTab("run");
    setTimeout(()=>document.querySelector("#errCard")?.scrollIntoView({behavior:"smooth", block:"start"}), 80); };
  // Red is reserved for what needs the user (UI review Q-1): with nothing
  // waiting, the log counts read neutral so the green empty state on the
  // issues page is not contradicted by a red pill above it.
  const needsUser = pending.length > 0;
  if(errorsState.loaded && (errorsState.errs || 0) > 0){ errEl.hidden = false;
    errEl.innerHTML = "";
    const b = el("button",{class:"btn btn-sm",title:"点此查看最近错误与警告",onclick:jumpToErrors});
    b.append(el("span",{class: needsUser ? "sb-err-t" : "mute"}, `日志：错误 ${errorsState.errs}`));
    if(errorsState.warns) b.append(el("span",{class: needsUser ? "sb-warn-t" : "mute"}, ` · 警告 ${errorsState.warns}`));
    errEl.append(b); }
  else if(errorsState.loaded && (errorsState.warns || 0) > 0){ errEl.hidden = false;
    errEl.innerHTML = "";
    const b = el("button",{class:"btn btn-sm",title:"点此查看最近错误与警告",onclick:jumpToErrors});
    b.append(el("span",{class:"mute"}, `日志：警告 ${errorsState.warns}`));
    errEl.append(b); }
  else errEl.hidden = true;
  const cst = flowData && flowData.cost;
  $("sbCost").textContent = cst && cst.calls
    ? `估算 ${fmtUsd(cst.usd)} · 令牌 ${((cst.input_tokens||0)+(cst.output_tokens||0)).toLocaleString("en-US")}` : "";
  $("sbCost").title = "按价格表（设置 → 模型价格）折算的估算值；未计量的调用（执行器未上报用量，如部分 OpenCode 调用）不计入";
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
    box.append(el("div",{class:"ov-empty"}, flowData.note || "四个角色都还没有用量记录（空闲）。"));
}
/* Project status strip inside the flow card (the old 项目总览 column is
   gone): task-state counts for the current project, repo trouble, and
   config problems. Name/path/branch live in the status bar + settings. */
function renderOverview(){
  const box = $("flowMeta"); if(!box) return;
  box.innerHTML = "";
  if(!ovLoaded){
    box.append(el("span",{class:"hint"},"正在读取项目状态…"));
    renderFlowOverview();
    return;
  }
  if(ov.error || !Array.isArray(ov.projects)){
    box.append(el("span",{class:"fm-err"},"项目状态读取失败：" + (ov.error || "没有返回数据")),
      el("button",{class:"btn btn-sm",onclick:()=>loadOverview()},"重试"));
    renderFlowOverview();
    return;
  }
  const p = ov.projects.find(x=>x.id===current);
  if(!ov.projects.length){
    box.append(el("span",{class:"hint"},"还没有登记任何项目，点顶部项目名、选「添加项目」登记一个（只登记路径，不改仓库）。"));
  } else if(!p){
    box.append(el("span",{class:"hint"},"未选择项目：请点顶部项目名切换。"));
  } else {
    const kinds = Object.entries(p.counts || {}).filter(([,v])=>v);
    const wrap = el("div",{class:"ov-counts"});
    wrap.title = "当前项目全部任务按状态的计数（与看板是同一批任务）";
    if(!kinds.length) wrap.append(el("span",{class:"none"},"还没有任务（先完成第 1 步：规划并保存任务）"));
    else wrap.append(el("span",{class:"fm-label"},"累计任务"));
    for(const [k,v] of kinds)
      wrap.append(el("span",{class:["BLOCKED","FAILED"].includes(k)?"c-err":"",title:`状态：${STATUS[k]||k}`}, (STATUS[k]||k) + " " + v));
    box.append(wrap);
    if(p.repo_ok === false) box.append(el("span",{class:"fm-err"},"仓库路径不存在"));
  }
  const problems = ov.problems || [];
  if(problems.length){
    box.append(el("span",{class:"fm-warn"},`⚠ ${problems.length} 项配置待处理`),
      el("button",{class:"btn btn-sm primary",onclick:()=>showTab("settings")},"去模型设置"),
      el("button",{class:"btn btn-sm",onclick:()=>start("config_check")},"检查配置"));
  }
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
      const _warns = (d.errors || []).filter(e => e.level === "WARN" || e.level === "WARNING").length;
      errorsState = {loaded:true, errs:(d.failed_jobs || []).length + (d.errors || []).length - _warns,
        warns:_warns, count:(d.failed_jobs || []).length + (d.errors || []).length, msg:""};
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
