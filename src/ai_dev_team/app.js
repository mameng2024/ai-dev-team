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
  if(tab==="board" && !$("boardFrame").src) $("boardFrame").src = "/dashboard?"+q;
  if(tab==="settings" && !$("settingsFrame").src) $("settingsFrame").src = "/settings?"+q;
  if(tab==="run"){ refresh(); pollFlow(); }
}

// ---------- overview
async function refresh(){
  if(document.visibilityState==="hidden") return;   // don't spawn git just for a hidden tab
  try { ov = await api("/api/overview"); } catch(e){ return; }
  const ready = $("ready");
  if(ov.problems.length){ ready.className="pill warn"; ready.textContent=`还差 ${ov.problems.length} 项设置`; }
  else { ready.className="pill"; ready.textContent="已就绪"; }
  ready.onclick = () => showTab("settings");
  if(!ov.projects.find(p=>p.id===current)) current = ov.projects[0]?.id || "";
  renderAll();
}
let lastKey = "";
function renderAll(force){
  const key = JSON.stringify([ov, current, jobsCache.filter(j=>j.status==="running").map(j=>j.id)]);
  if(!force && key===lastKey) return;
  if(!force && document.activeElement && ["req","npath","nid","nbranch","accnote"].includes(document.activeElement.id)) return;
  lastKey = key; renderProjects(); renderDetail();
}
function renderProjects(){
  const box=$("projects"); box.innerHTML="";
  if(!ov.projects.length){ box.append(el("div",{class:"empty"},"还没有项目，先在下面添加一个。")); return; }
  for(const p of ov.projects){
    const c=p.counts||{}, done=c.COMPLETED||0;
    box.append(el("div",{class:"proj"+(p.id===current?" on":""), onclick:()=>{current=p.id; localStorage.setItem("aidt.project",p.id); $("req") && ($("req").id="req-old"); renderAll(true);}},
      el("b",{},p.name||p.id), el("div",{class:"path"},p.repo_path),
      el("div",{class:"mini"}, el("span",{},`任务 ${p.total}`), el("span",{},`完成 ${done}`),
        (c.BLOCKED? el("span",{style:"color:#c62828"},`阻塞 ${c.BLOCKED}`):""),
        p.integration?.commits?.length ? el("span",{},`待你合并 ${p.integration.commits.filter(x=>x.includes("Merge ")).length}`):"")));
  }
}
function busy(kind){ return jobsCache.some(j=>j.status==="running" && j.project===current && (!kind || j.kind===kind)); }
function renderDetail(){
  const box=$("detail");
  const keepReq = $("req")?.dataset.project===current ? $("req").value : undefined;
  box.innerHTML="";
  if(ov.problems.length){
    box.append(el("div",{class:"card"}, el("h3",{},"开始前还需要"),
      el("ul",{class:"problems"}, ov.problems.map(p=>el("li",{},p))),
      el("div",{class:"row"}, el("button",{class:"btn primary",onclick:()=>showTab("settings")},"去模型设置"),
        el("button",{class:"btn",onclick:()=>start("opencode_check")},"检查 OpenCode"),
        el("button",{class:"btn",onclick:()=>start("config_check")},"检查配置"))));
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

  const req = el("textarea",{id:"req",placeholder:"例如：给 MiniTot 增加夜间模式，设置页可以切换，默认跟随系统"});
  req.dataset.project = current;
  req.value = keepReq ?? (localStorage.getItem("aidt.req."+current) || "");
  req.oninput = () => localStorage.setItem("aidt.req."+current, req.value);
  box.append(el("div",{class:"card"+(planned?"":" step-current")}, el("h3",{},"① 写需求，让 Manager 和 Architect 规划"), req,
    el("div",{class:"row",style:"margin-top:10px"},
      el("button",{class:"btn primary",disabled:running?"":null,onclick:()=>start("plan",{project:p.id,request:req.value,save:true})},"规划并保存任务")),
    el("div",{class:"hint"},"规划会调用 Manager 和 Architect 模型，并把任务写入看板。")));

  box.append(el("div",{class:"card"+(planned?"":" step-locked")}, el("h3",{},"② 开发", planned?"":lockBadge()),
    el("div",{class:"row"},
      el("button",{class:"btn primary",disabled:devDisabled?"":null,onclick:()=>start("run",{project:p.id,mode:"opencode"})},"开始正式开发"),
      el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>start("merge",{project:p.id})},"处理合并队列"),
      el("button",{class:"btn",disabled:devDisabled?"":null,onclick:()=>start("recover")},"恢复中断任务"),
      el("button",{class:"btn",disabled:(devDisabled||!c.BLOCKED)?"":null,onclick:()=>{ if(confirm("把最新计划里阻塞的任务重新排队？旧计划的任务不受影响。")) start("retry_blocked",{project:p.id}); }},"重试阻塞任务")),
    el("div",{class:"hint"}, (planned ? "OpenCode 在独立 worktree 写代码，测试、审核后合并到集成分支；main 不会被改动。" : "先完成第①步：写出需求并点击“规划并保存任务”，这里才会启用。")
      + (ov.concurrency ? ` 有效并发 ${ov.concurrency.effective}（配置 ${ov.concurrency.configured}，Developer ${ov.concurrency.developers}）。` : "")
      + (ov.process_probe === false ? " 系统进程探测不可用：中断的租约只会在到期后恢复。" : "")),
    running ? el("div",{class:"hint"},"这个项目正在执行操作，结束或停止后才能开始新的。") : ""));

  box.append(acceptanceCard(p, running, planned));

  const integ = p.integration, acc = p.acceptance || {};
  const canMerge = acc.status==="APPROVED" && !running;
  box.append(el("div",{class:"card"+(planned?"":" step-locked")}, el("h3",{},"④ 检查集成分支，合并到 main", planned?"":lockBadge()),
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
    ] : el("div",{class:"empty"}, planned ? (integ ? "集成分支没有未合并到 main 的提交。" : "还没有完成合并的任务。") : "先完成第①步：规划并保存任务，然后开始开发。")));
}

function trapFocus(mask, onEscape){
  const prev = document.activeElement;
  const items = () => [...mask.querySelectorAll('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')].filter(x=>!x.disabled);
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
    el("div",{class:"mini"}, el("span",{},ACC[acc.status]||acc.status), acc.stale? el("span",{style:"color:#b26a00"},"集成分支有新改动，需要重新验收"):""));
  if(acc.progress?.running){
    const STEP={tests:"跑测试",commands:"跑验收命令",contract:"校验契约",changes:"汇总改动",manager:"Manager 逐条对照",report:"生成报告"};
    const since = acc.progress.since ? new Date(acc.progress.since.replace(" ","T")+"Z").toLocaleTimeString("zh-CN",{hour12:false}) : "";
    card.append(el("div",{class:"hint"},"正在进行："+(STEP[acc.progress.step]||"准备中")+(since?" · 开始于 "+since:"")));
  }
  if(acc.status==="NO_PLAN"){ card.append(el("div",{class:"hint"}, planned ? "用“规划并保存任务”后，这里会列出完成标准和检查方式。" : "先完成第①步：规划并保存任务，这里才会显示验收标准。")); return card; }
  if(acc.status==="IN_PROGRESS"){ card.append(el("div",{class:"hint"},`还有 ${acc.pending.length} 个任务没完成：${acc.pending.join(", ")}`)); return card; }
  card.append(el("div",{class:"hint"},"先由程序在集成分支跑检查命令和全部测试，Manager 再逐条对照完成标准；没证据的不会算通过，看不出来的交给你。"));
  if(acc.checks?.length){
    const det=el("details",{class:"more"},el("summary",{},"将执行的验收检查（完整命令）"));
    for(const chk of acc.checks) det.append(el("div",{class:"mono",style:"padding:3px 0;white-space:pre-wrap"},
      chk.kind==="command" ? "$ "+chk.display : "人工："+chk.display));
    card.append(det);
  }
  card.append(el("div",{class:"row",style:"margin:8px 0"},
    el("button",{class:"btn"+(acc.status==="NEEDS_MANAGER_CHECK"?" primary":""),disabled:running?"":null,onclick:()=>start("acceptance",{project:p.id})},
      acc.manager ? "重新做 Manager 验收" : "开始 Manager 验收")));
  const m = acc.manager?.payload;
  if(acc.check_results?.length){
    const det=el("details",{class:"more"},el("summary",{},"验收命令执行结果（输出）"));
    for(const r of acc.check_results){
      const ok = r.refused ? false : (!r.timed_out && r.exit_code===0);
      det.append(el("div",{class:"mono",style:"padding:3px 0"},
        el("b",{style:`color:${ok?"#2e7d32":"#c62828"}`},(ok?"✓ ":"✗ ")+r.command),
        el("span",{style:"color:#6e6e73"},r.refused?` · 未执行：${r.refused}`
          :` · 退出码 ${r.exit_code}${r.timed_out?" · 超时":""} · ${(r.duration_s||0).toFixed(1)}s`),
        (!ok && r.output_tail) ? el("pre",{class:"out"},r.output_tail) : ""));
    }
    card.append(det);
  }
  if(m && !acc.stale){
    card.append(el("div",{class:"mini"}, el("span",{},`测试 ${m.tests_passed?"通过":"未通过"}`), m.manager_model_ok? "" : el("span",{style:"color:#b26a00"},"Manager 模型没有响应，只有程序检查结果")));
    card.append(el("div",{class:"col",style:"gap:6px;margin-top:6px"}, m.criteria.map(c=>{
      const [txt,color] = CRIT[c.status];
      return el("div",{class:"step"},
        el("b",{},c.criterion),
        el("p",{}, el("span",{style:`color:${color};font-weight:600`},txt), ` · ${BY[c.decided_by]||c.decided_by}`),
        c.evidence? el("p",{style:"white-space:pre-wrap;font-size:12px;color:#555"},c.evidence.slice(0,600)) : "",
        c.status==="needs_human" && c.how_to_verify ? el("p",{},"怎么验："+c.how_to_verify) : "");
    })));
    if(m.summary) card.append(el("p",{},"Manager："+m.summary));
    if(m.human_focus?.length) card.append(el("ul",{}, m.human_focus.map(x=>el("li",{},x))));
    if(m.screenshots?.length){
      const q = "token="+encodeURIComponent(TOKEN)+"&project="+encodeURIComponent(p.id);
      card.append(el("div",{class:"row",style:"flex-wrap:wrap;gap:6px"}, m.screenshots.slice(0,12).map(s=>{
        const url = "/api/acceptance/file?"+q+"&path="+encodeURIComponent(s);
        return el("a",{href:url,target:"_blank",title:s}, el("img",{src:url,style:"height:90px;border:1px solid #ddd;border-radius:6px"}));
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
async function loadErrors(){
  let d; try { d = await api("/api/errors"); } catch(e){ return; }
  const rows=[...(d.failed_jobs||[]).map(j=>({
      label:`${j.label}${j.project?" · "+j.project:""} 失败（退出码 ${j.exit_code}）`+
        (j.error?.code?` · ${j.error.code}`:""),
      detail:(j.error?.hint?j.error.hint+"\n\n":"")+(j.tail||[]).join("\n")})),
    ...(d.errors||[]).map(e=>({label:`${e.level} ${e.logger}: ${e.message}`,
      detail:e.run_id?"运行 "+e.run_id:""}))];
  $("errCard").hidden = !rows.length;
  const box=$("errList"); box.innerHTML="";
  for(const r of rows.slice(0,8)) box.append(el("details",{},
    el("summary",{},r.label), el("pre",{},r.detail||"（无输出）")));
}
async function loadJobs(){
  try { jobsCache = (await api("/api/jobs")).jobs; } catch(e){ return; }
  const box=$("jobs"); box.innerHTML="";
  renderAll();
  loadErrors();
  if(!jobsCache.length) box.append(el("div",{class:"empty"},"还没有操作。"));
  for(const j of jobsCache){
    const t=new Date(j.started*1000).toLocaleTimeString();
    box.append(el("div",{class:"job"+(j.id===jobId?" on":""),onclick:()=>selectJob(j.id)},
      el("span",{class:"dot "+j.status}), el("span",{},`${j.label}${j.project?" · "+j.project:""}`),
      el("span",{class:"spacer"}), el("span",{class:"empty"},`${JOBST[j.status]} ${t}`)));
  }
}
function selectJob(id){ jobId=id; since=0; $("log").textContent=""; pollLog(); loadJobs(); }
async function pollLog(){
  if(!jobId) return;
  let j; try { j = await api(`/api/jobs/${jobId}?since=${since}`); } catch(e){ return; }
  const pre=$("log"), atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
  if(j.lines.length){ pre.textContent += j.lines.join("\n") + "\n"; if(atBottom) pre.scrollTop = pre.scrollHeight; }
  since = j.next;
  $("logTitle").textContent = `${j.label}${j.project?" · "+j.project:""} — ${JOBST[j.status]}${j.exit_code!=null&&j.status==="failed"?" (退出码 "+j.exit_code+")":""}`;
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
function shortModel(m){ return (m||"").replace(/^openrouter\//,""); }
function renderAgents(d){
  for(const r of ["manager","architect","developer","reviewer"]){
    const info = d.roles[r] || {}, box = $("ag-"+r);
    box.classList.toggle("thinking", !!info.thinking);
    let state = info.thinking ? `思考中 ${flowSecs(info.elapsed_s)}` : "空闲";
    if(r==="developer" && info.count>1) state = `${info.count} 个在开发`;
    const st = box.querySelector(".state"); st.textContent = state; st.title = state;
    const m = box.querySelector(".model"); m.textContent = info.model ? "模型 " + shortModel(info.model) : "模型 未配置"; m.title = info.model || "";
    const t = box.querySelector(".task");
    t.textContent = info.thinking ? (info.activity || info.task_title || (info.task_id ? "任务 " + info.task_id : (r==="manager"||r==="architect" ? "规划 / 验收" : "进行中"))) : "当前没有任务";
    t.title = t.textContent;
    if(r==="developer"){
      const b = box.querySelector(".badges"); b.innerHTML = "";
      for(const a of info.active||[]) b.append(el("span",{title:(a.model||"")+(a.task_title?" · "+a.task_title:(a.task_id?" · "+a.task_id:""))}, `${a.id}${a.task_title?" · "+a.task_title:(a.task_id?" · "+a.task_id.split(":").pop():"")}`));
    }
  }
}
// Line endpoints between the four blocks (2x2: Manager | Architect / Reviewer | Developer).
function edgePoints(from, to, flow){
  const fr = flow.getBoundingClientRect();
  const R = id => { const b=$("ag-"+id).getBoundingClientRect();
    return {l:b.left-fr.left, r:b.right-fr.left, t:b.top-fr.top, b:b.bottom-fr.top, cx:(b.left+b.right)/2-fr.left, cy:(b.top+b.bottom)/2-fr.top}; };
  const a = R(from), z = R(to), pad = 6;
  const k = from+">"+to;
  if(k==="manager>architect") return [a.r+pad, a.cy, z.l-pad, z.cy, "above"];
  if(k==="architect>developer") return [a.cx, a.b+pad, z.cx, z.t-pad, "left"];
  if(k==="developer>reviewer") return [a.l-pad, a.cy-9, z.r+pad, z.cy-9, "above"];
  if(k==="reviewer>developer") return [a.r+pad, a.cy+9, z.l-pad, z.cy+9, "below"];
  if(k==="reviewer>manager") return [a.cx, a.t-pad, z.cx, z.b+pad, "right"];
  return null;
}
function renderEdges(d){
  const flow = $("flow"), g = $("flowEdges"), defs = $("flowSvg").querySelector("defs");
  if(!flow.offsetWidth) return;  // tab hidden
  g.innerHTML = ""; defs.innerHTML = "";
  const NS = "http://www.w3.org/2000/svg";
  const mk = (tag, attrs) => { const e=document.createElementNS(NS, tag); for(const [k,v] of Object.entries(attrs)) e.setAttribute(k,v); return e; };
  for(const e of d.edges){
    const p = edgePoints(e.from, e.to, flow); if(!p) continue;
    const [x1,y1,x2,y2,side] = p, k = e.from+">"+e.to, color = e.active ? (EDGE_COLOR[k]||"#2f5bea") : "#d4d4cf";
    const id = "arrow-"+e.from+"-"+e.to;
    const marker = mk("marker",{id, viewBox:"0 0 10 10", refX:"6", refY:"5", markerWidth:"3.2", markerHeight:"3.2", orient:"auto-start-reverse"});
    marker.append(mk("path",{d:"M0,0 L10,5 L0,10 z", fill:color})); defs.append(marker);
    const line = mk("path",{d:`M${x1},${y1} L${x2},${y2}`, class:"edge"+(e.active?" on":""), "marker-end":`url(#${id})`, "data-edge":k});
    line.style.stroke = color;
    const title = mk("title",{}); title.textContent = `${e.label}${e.last_at?" · 上次 "+new Date(e.last_at).toLocaleTimeString():""}`; line.append(title);
    g.append(line);
    const mx=(x1+x2)/2, my=(y1+y2)/2;
    if((side==="left"||side==="right") && flow.offsetWidth < 320) continue;  // too narrow: label stays in the line's tooltip
    const pos = {above:[mx,my-8,"middle"], below:[mx,my+16,"middle"], right:[mx+10,my+4,"start"], left:[mx-10,my+4,"end"]}[side];
    const txt = mk("text",{x:pos[0], y:pos[1], "text-anchor":pos[2], class:"elabel"+(e.active?" on":"")});
    if(e.active) txt.style.fill = color;
    txt.textContent = e.label; g.append(txt);
  }
}
function renderFlow(d){ if(!d) return; flowData = d; renderAgents(d); renderEdges(d); }
async function pollFlow(){
  if(document.visibilityState!=="visible" || !$("runView").classList.contains("on")) return;
  try { renderFlow(await api("/api/flow"+(current?`?project=${encodeURIComponent(current)}`:""))); } catch(e){}
}
window.addEventListener("resize", ()=>flowData && renderEdges(flowData));
document.addEventListener("visibilitychange", pollFlow);
setInterval(pollFlow, 1500);

function connectEvents(){
  if(!window.EventSource) return;
  const t=new URLSearchParams(location.search).get("token")||"";
  const es=new EventSource("/api/events/stream?token="+encodeURIComponent(t));
  let timer=null;
  es.addEventListener("change",()=>{
    if(timer) return;
    timer=setTimeout(()=>{ timer=null; if(document.visibilityState==="visible"){
      refresh(); loadJobs(); pollFlow();
    }},300);
  });
}
for(const el2 of document.querySelectorAll(".agent .name[data-role]")){
  const r=el2.dataset.role, [zh,en]=AIDT.label("role",r).split(" ");
  el2.textContent=""; el2.append(zh+" "); el2.append(el("small",{},en||""));
}
connectEvents();
refresh(); loadJobs();
setInterval(()=>{ refresh(); loadJobs(); }, 4000);
pollFlow();
setInterval(()=>{ const j=jobsCache.find(x=>x.id===jobId); if(!j || j.status==="running") pollLog(); }, 1000);
