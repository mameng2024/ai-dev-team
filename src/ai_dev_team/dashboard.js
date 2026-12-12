const TOKEN = new URLSearchParams(location.search).get("token");
const IN_IFRAME = !!new URLSearchParams(location.search).get("embed") && window.parent !== window;
if (new URLSearchParams(location.search).get("embed")) document.body.classList.add("embed");
document.getElementById("navRun").href = "/?token=" + encodeURIComponent(TOKEN);
document.getElementById("navBoard").href = "/dashboard?token=" + encodeURIComponent(TOKEN);
document.getElementById("navIssues").href = "/?token=" + encodeURIComponent(TOKEN) + "&view=issues";
document.getElementById("navSettings").href = "/settings?token=" + encodeURIComponent(TOKEN);
function isPageVisible(){
  return document.visibilityState === "visible" && (!window.frameElement || window.frameElement.offsetParent !== null);
}
const ORDER = ["RUNNING","ASSIGNED","TESTING","REVIEWING","REWORK","MERGE_QUEUED","READY","PENDING","BLOCKED","FAILED","MERGED","COMPLETED","CANCELLED"];
const CN = AIDT.words.status;
function el(tag, attrs={}, ...kids){ const e=document.createElement(tag);
  for (const [k,v] of Object.entries(attrs)) { if(k==="class") e.className=v; else if(k.startsWith("on") && typeof v==="function") e[k]=v; else if(v!=null) e.setAttribute(k,v); }
  for (const k of kids.flat()) e.append(k?.nodeType ? k : document.createTextNode(k ?? "")); return e; }
function ago(ts){ if(!ts) return ""; const d=new Date(ts.replace(" ","T")+"Z"); const s=(Date.now()-d)/1000;
  if(s<60) return `${Math.max(0,s|0)} 秒前`;
  if(s<3600) return `${s/60|0} 分钟前`;
  if(s<86400) return `${s/3600|0} 小时前`;
  // Older than a day: the one absolute format used app-wide, MM/DD HH:MM
  // (shared with the run page through AIDT.fmt).
  return AIDT.fmt.mdhm(d); }
function longText(cls, short, full, detKey){
  return full.length <= 120 ? el("div",{class:cls},short)
    : el("details",detKey?{"data-det-key":detKey}:{}, el("summary",{class:cls},short+" …（展开）"),
        el("div",{class:cls},full));
}
function saveOpenDetails(root){
  return new Set([...root.querySelectorAll("details[data-det-key][open]")].map(d=>d.dataset.detKey));
}
function restoreOpenDetails(root, open){
  if(!open.size) return;
  for(const d of root.querySelectorAll("details[data-det-key]")) if(open.has(d.dataset.detKey)) d.open = true;
}
let projectsLoaded=false, lastLoadAt=0, sseOpen=false, netErrs=0;
let initialProject = new URLSearchParams(location.search).get("project") || "";
async function load(){
  lastLoadAt = Date.now();
  const pSel=document.getElementById("project");
  const p=pSel.value || (!projectsLoaded ? initialProject : "");
  const picked=new URLSearchParams(location.search).get("run")||"";
  const qs=new URLSearchParams(); if(p) qs.set("project",p); if(picked) qs.set("run",picked);
  let r;
  try { r=await fetch("/api/dashboard?"+qs,{headers:{"X-Token":TOKEN}}); }
  catch(e){ netErrs++; document.getElementById("connBanner").hidden = netErrs < 2; return; }
  if(r.status===403){ document.body.innerHTML="<p style='padding:24px'>无法加载，请用命令行打印的完整链接打开。</p>"; return; }
  if(!r.ok){ netErrs++; document.getElementById("connBanner").hidden = netErrs < 2; return; }
  netErrs = 0; document.getElementById("connBanner").hidden = true;
  const d=await r.json();
  if(!projectsLoaded){
    d.projects.forEach(x=>pSel.append(el("option",{value:x.id},x.name||x.id)));
    if(initialProject && d.projects.some(x=>x.id===initialProject)) pSel.value = initialProject;
    projectsLoaded=true;
  }
  const counts=d.counts||{};
  const allTasks = d.tasks||[];
  const taskMap = new Map(allTasks.map(x=>[x.id, x]));
  const inProg = (counts.RUNNING||0)+(counts.ASSIGNED||0)+(counts.TESTING||0)+(counts.REVIEWING||0)+(counts.REWORK||0)+(counts.MERGE_QUEUED||0);
  const blkFail = (counts.BLOCKED||0)+(counts.FAILED||0);
  const doneClosed = (counts.COMPLETED||0)+(counts.MERGED||0)+(counts.CANCELLED||0);
  const c=document.getElementById("counts"); c.innerHTML="";
  const total=allTasks.length;
  // Six zeros under a project total of 103 read as lost data (UI review
  // P1): the label names the scope, and an all-zero run folds into one line
  // instead of a row of zero chips.
  const picks=[["全部任务",total,""],["进行中",inProg,"IN_PROGRESS"], ["就绪",counts.READY||0,"READY"],
               ["等待依赖",counts.PENDING||0,"PENDING"], ["阻塞/失败",blkFail,"BLOCKED_OR_FAILED"],
               ["完成",doneClosed,"DONE_OR_CLOSED"]];
  // Empty run: one statement only (UI review 图3) — body.board-empty hides
  // the 任务 heading, the search box and the empty table card, and no
  // empty-body row is appended below.
  document.body.classList.toggle("board-empty", total === 0 && !d.note);
  if(total === 0 && !d.note){
    c.append(el("div",{class:"chips-empty"},"本次运行无任务。"));
  } else {
    for(const [lbl,num,key] of picks){
      const title = key==="DONE_OR_CLOSED" ? "包含已合并和已关闭任务" : key==="IN_PROGRESS" ? "包含待合并任务" : "";
      const btn = el("button",{type:"button",class:"chip"+(num===0?" zero":"")+(statusFilter===key?" on":""),title,
        onclick:()=>{ statusFilter = statusFilter===key ? "" : key; load(); }},
        el("b",{},String(num)), el("span",{},lbl));
      c.append(btn);
    }
    if(d.note) c.append(el("div",{class:"chip mute"},d.note));
  }
  renderRuns(d);
  jkIdx = -1;
  const tb=document.getElementById("tasks"); const openTbl=saveOpenDetails(tb); tb.innerHTML="";
  const cv=document.getElementById("cardView"); const openCards=saveOpenDetails(cv); cv.innerHTML="";
  const q = searchQuery.trim().toLowerCase();
  const tasks=[...allTasks].filter(t=>{
    if(statusFilter==="IN_PROGRESS" && !["RUNNING","ASSIGNED","TESTING","REVIEWING","REWORK","MERGE_QUEUED"].includes(t.status)) return false;
    if(statusFilter==="BLOCKED_OR_FAILED" && !["BLOCKED","FAILED"].includes(t.status)) return false;
    if(statusFilter==="DONE_OR_CLOSED" && !["COMPLETED","MERGED","CANCELLED"].includes(t.status)) return false;
    if(statusFilter && !["IN_PROGRESS","BLOCKED_OR_FAILED","DONE_OR_CLOSED"].includes(statusFilter) && t.status!==statusFilter) return false;
    if(q && !(`${t.id} ${t.title||""} ${t.assigned_worker||""} ${t.assigned_name||""}`).toLowerCase().includes(q)) return false;
    return true;
  }).sort((a,b)=>ORDER.indexOf(a.status)-ORDER.indexOf(b.status));
  // The scope lives on the run bar alone (UI review K-1): the table heading
  // just says 任务, and the empty states still explain why there is nothing.
  document.getElementById("runHint").textContent = d.run ? "" : allTasks.length
    ? "（本次启动暂无新运行，以下为历史任务）" : "（本次启动还没有运行）";
  if(!tasks.length && allTasks.length) tb.append(el("tr",{},el("td",{colspan:7,class:"mute"},"没有匹配当前筛选的任务。")));
  for(const t of tasks){
    const notes=t.rework_notes||[]; const lastNote=notes.length?notes[notes.length-1]:"";
    const rv=(t.last_review||"").trim();
    const rvCls=!rv?(t.retry_count?"review-warn":"mute")
      :rv.startsWith("PASS")?"review-pass"
      :(rv.startsWith("REWORK")||rv.startsWith("BLOCKED"))?"review-rework":"review-warn";
    // The verdict is prose, not a shout (UI review K-3): 通过 · 100 in the
    // same Chinese as its neighbours instead of a bold "PASS 100".
    const pass = /^PASS\b[\s:：-]*([0-9.]+)?/i.exec(rv);
    const rvText = pass ? ("通过" + (pass[1] ? " · " + pass[1] : "")) : (rv || (t.retry_count?"无审核记录（看返工原因）":"未审核"));
    const isBlk = t.status==="BLOCKED" || t.status==="FAILED";
    const row=el("tr",{class:"click"+(t.id===taskFilter?" sel":"")+(isBlk?" is-blocked":""),title:"点击查看详情与模型调用"},
      el("td",{},el("span",{class:"st "+t.status},CN[t.status]||t.status)),
      el("td",{},el("div",{class:"ttl",title:(t.title||"")+(t.branch_name?" · "+t.branch_name:"")},
           el("span",{class:"mono mute"},t.id.split(":").pop())," ",t.title||""),
         taskExtras(t),
         (lastNote && t.status!=="COMPLETED")?longText("rework","最近返工："+lastNote,notes.join("\n"),"tbl:"+t.id+":rework"):"",
         t.last_error?longText("err",t.last_error.slice(0,80),t.last_error,"tbl:"+t.id+":err"):""),
      el("td",{class:"deps"}, renderDeps(t.depends_on, taskMap)),
      el("td",{},el("div",{title:t.assigned_worker||""},whoName(t)),
        (()=>{ const m=t.active_model||t.assigned_model; if(!m) return "";
          const who=t.active_model&&t.active_role&&t.active_role!==t.assigned_worker
            ?(ROLE[t.active_role]||t.active_role)+" · ":"";
          const line=el("div",{class:"mono mute taskmodel",title:m},who+modelLabel(m));
          if(t.active_model) line.prepend(el("span",{class:"taskdot"}));
          return line; })()),
      el("td",{title:notes.join("\n")},t.retry_count+"/"+t.max_retries),
      el("td",{},el("span",{class:rvCls},rvText)),
      el("td",{class:"mute upd"},ago(t.updated_at)));
    const openTask=()=>{ taskFilter = taskFilter===t.id ? "" : t.id; load(); };
    row.tabIndex=0; row.setAttribute("role","button");
    row.setAttribute("aria-label", `${CN[t.status]||t.status}：${t.title||t.id}，点击只看这个任务的模型调用`);
    row.onclick=openTask;
    row.onkeydown=e=>{ if(e.key==="Enter"||e.key===" "){ e.preventDefault(); openTask(); } };
    tb.append(row);
    const card=el("article",{class:"taskcard"+(t.id===taskFilter?" sel":"")+(isBlk?" is-blocked":""),tabindex:"0",role:"button",
        "aria-label":`${CN[t.status]||t.status}：${t.title||t.id}`},
      el("div",{class:"meta"},el("span",{class:"st "+t.status},CN[t.status]||t.status),
        t.active_model?el("span",{"class":"modelchip"},
          (ROLE[t.active_role]||t.active_role||"")+" · "+modelLabel(t.active_model)):""),
      el("h3",{},t.title||t.id),
      el("div",{class:"mono meta"},t.id+(whoName(t)?" · "+whoName(t):"")),
      (lastNote && t.status!=="COMPLETED")?el("details",{"data-det-key":"card:"+t.id+":rework"},el("summary",{},"最近返工"),el("div",{class:"rework"},notes.join("\n"))):"",
      t.last_error?el("details",{"data-det-key":"card:"+t.id+":err"},el("summary",{},"最近错误"),el("div",{class:"err"},t.last_error)):"",
      el("div",{class:"meta"},`依赖 ${t.depends_on||"—"} · 返工 ${t.retry_count}/${t.max_retries} · ${ago(t.updated_at)}`),
      taskExtras(t));
    card.onclick=openTask;
    card.onkeydown=e=>{ if(e.key==="Enter"||e.key===" "){ e.preventDefault(); openTask(); } };
    cv.append(card);
  }
  restoreOpenDetails(tb, openTbl);
  restoreOpenDetails(cv, openCards);
  const ev=document.getElementById("events"); ev.innerHTML="";
  for(const e of d.events){ let pl=""; try{ const o=JSON.parse(e.payload_json||"{}");
      pl=Object.entries(o).map(pair=>pair[0]+"="+(typeof pair[1]==="object"?JSON.stringify(pair[1]):pair[1])).join(" "); }catch(err){}
    ev.append(el("tr",{},el("td",{class:"mute",style:"white-space:nowrap"},ago(e.created_at)),
      el("td",{},el("b",{},e.event_type)," ",el("span",{class:"mono"},e.task_id||""),el("div",{class:"mute mono"},pl.slice(0,200))))); }
  if(!d.events.length) ev.append(el("tr",{},el("td",{class:"mute"},"暂无事件：任务被创建、状态变化时，会按时间记在这里。")));
  const us=document.getElementById("usage"); us.innerHTML="";
  for(const u of d.usage) us.append(el("tr",{},el("td",{class:"mono"},u.model_id+(u.status!=="OK"?" ("+u.status+")":"")),
    el("td",{},String(u.calls)),el("td",{},(u.input_tokens||0).toLocaleString("en-US")),el("td",{},(u.output_tokens||0).toLocaleString("en-US")),
    el("td",{},(u.cache_read_tokens>0&&u.input_tokens>0)?Math.round(u.cache_read_tokens/u.input_tokens*100)+"%":"—")));
  if(!d.usage.length) us.append(el("tr",{},el("td",{colspan:5,class:"mute"},"暂无用量：还没有被计量的模型调用。运行一次规划或开发后，这里会按模型汇总调用次数与令牌。")));
  renderTaskDrawer(taskMap.get(taskFilter), taskMap);
  await loadCalls(p);
  const st=document.getElementById("stamp");
  if(st){
    // One icon instead of a sentence (UI review P1): the header already
    // carries health, cost and the view toggle. The dot says live/polling,
    // the time says when, the title explains the rest.
    st.textContent="更新于 "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
    st.title=(sseOpen||IN_IFRAME)?"实时同步：服务端推送，状态变化即刷新":"每 5 秒刷新一次（实时推送不可用）";
  }
}
const RUNST={running:"进行中",succeeded:"完成",failed:"失败",stopped:"已停止"};
// The run kind doubles as the label when no label was given ("run" ->
// "运行"): showing it next to 最近一次运行 / in the run switch repeats
// the word three times on one bar (v10.44, Fable 5-7). A bare kind of
// "运行" reads as no label at all; any other kind still shows.
function runKindLabel(r){ const k = (r.label || r.kind || ""); return k === "运行" ? "" : k; }
function runTime(ts){ return ts?AIDT.fmt.mdhm(new Date(ts*1000)):"—"; }
function modelLabel(m){ const s=(m||"").replace(/^openrouter\//,""); return s.split("/").pop()||s; }
function taskExtras(t){
  const bits=[];
  if(t.diff) bits.push(el("span",{class:"diffstat",title:"最近一次审核时的改动量"},
    el("span",{class:"add"},`+${t.diff.added}`), " ",
    el("span",{class:"del"},`−${t.diff.removed}`), ` · ${t.diff.files} 文件`));
  if(t.cost_usd!=null) bits.push(el("span",{class:"mute"},`估算 ${AIDT.fmt.usd(t.cost_usd)}`));
  if(t.status==="MERGE_QUEUED") bits.push(el("span",{class:"mergechip"},"可合并"));
  else if(t.merge_sha) bits.push(el("span",{class:"mergechip done"},"已合并"));
  if(!bits.length) return "";
  const wrap=el("div",{class:"taskextras"});
  for(const b of bits){ wrap.append(b); }
  return wrap;
}
function whoName(t){ return t.assigned_name || t.assigned_worker || ""; }
function renderLive(d, box){
  const calls=d.active||[]; if(!calls.length) return;
  const seen=new Set(), row=el("div",{class:"livebar"},el("span",{class:"mute"},"当前运行模型"));
  for(const a of calls){
    const key=(a.role||"")+":"+(a.model||""); if(seen.has(key)) continue; seen.add(key);
    const who=roleLabel(a.role)||"模型";
    row.append(el("span",{class:"modelchip",title:(a.role||"")+" · "+(a.model||"")},
      who+" · "+modelLabel(a.model)));
    if(seen.size>=6) break;
  }
  box.append(row);
}
function runStatusClass(s){ return s==="running"?"RUNNING":s==="succeeded"?"COMPLETED":"BLOCKED"; }
function selectRun(id){ const u=new URL(location.href); u.searchParams.set("run",id); history.replaceState(null,"",u); taskFilter=""; load(); }
function renderRuns(d){
  const box=document.getElementById("runbar");
  box.innerHTML=""; const runs=d.runs||[];
  if(!d.run){ box.append(el("div",{class:"run empty"},(d.tasks||[]).length
    ? "本次启动暂无新运行 · 以下为历史任务"
    : "本次启动还没有运行 · 所有计数从 0 开始")); return; }
  const r=d.run; const live=["ASSIGNED","RUNNING","TESTING","REVIEWING","REWORK","MERGE_QUEUED"];
  const running=(d.tasks||[]).filter(t=>live.includes(t.status)).length;
  const failed=(d.tasks||[]).filter(t=>t.status==="FAILED").length;
  // One scope control (UI review K-1): the bar used to repeat the run three
  // ways (最近一次运行 / 运行记录 / 所选运行). It now reads 运行 [switch] and
  // adds 最近一次 only for the newest run; the chips carry no scope label.
  const latest = r.id === runs[0].id;
  const bar=el("div",{class:"run"},
    el("span",{class:"dot "+(r.status||"")}),
    el("span",{class:"run-label"},"运行"),
    runs.length > 1
      ? el("select",{class:"run-switch",title:"切换运行",
          onchange:e=>selectRun(e.target.value)},
          runs.map(x=>{ const o=el("option",{value:x.id},
            `${runTime(x.started)} · ${runKindLabel(x)?runKindLabel(x)+" · ":""}${RUNST[x.status]||x.status||""}`);
            if(x.id===r.id) o.selected=true; return o; }))
      : el("span",{class:"run-when"}, `${runTime(r.started)} · ${RUNST[r.status]||r.status||""}`),
    latest ? el("span",{class:"run-latest"},"最近一次") : "",
    running?el("span",{class:"mute"},"进行中 "+running):"",
    failed?el("span",{class:"mute"},"失败 "+failed):"");
  box.append(bar);
  renderLive(d, box);
}
let taskFilter="";
let statusFilter="";
let searchQuery="";
function renderDeps(raw, taskMap){
  const ids = Array.isArray(raw) ? raw : String(raw||"").split(/[\s,]+/).filter(Boolean);
  if(!ids.length) return el("span",{class:"mute"},"—");
  const wrap = el("div",{class:"dep-list"});
  for(const id of ids){
    const dep = taskMap?.get(id);
    const st = dep?.status;
    const cls = (st==="COMPLETED"||st==="MERGED") ? " ok" : ((st==="BLOCKED"||st==="FAILED") ? " bad" : "");
    const icon = cls===" ok" ? "✓ " : (cls===" bad" ? "✕ " : "");
    // Single-project view: the "project:" prefix repeats on every chip and
    // stacked chips grew the row (UI review K-4). Show the short id, keep
    // the full one in the title, and let the list run horizontally.
    wrap.append(el("span",{class:"dep-chip"+cls, title: dep ? `${id} (${CN[st]||st})` : id},
      icon + shortTaskId(id)));
  }
  return wrap;
}
function summarizeOutput(txt){
  const t = (txt || "").trim();
  if(t.startsWith("{")){ try { const o = JSON.parse(t); const bits = [];
      if(o.verdict) bits.push("判定 " + o.verdict);
      if(o.score != null) bits.push("分数 " + o.score);
      if(Array.isArray(o.criteria)) bits.push(o.criteria.length + " 条标准");
      if(o.summary) bits.push(String(o.summary));
      if(bits.length) return bits.join(" · ").slice(0, 90);
    } catch(e){ /* truncated preview: fall through to plain text */ } }
  return t.replace(/\s+/g, " ").slice(0, 80);
}
async function postJSON(path, body){
  const r = await fetch(path, {method:"POST", headers:{"X-Token":TOKEN,
    "Content-Type":"application/json"}, body: JSON.stringify(body)});
  const d = await r.json().catch(()=>({}));
  if(!r.ok) throw new Error(d.error || ("HTTP "+r.status));
  return d;
}
function renderTaskDrawer(t, taskMap){
  const box = document.getElementById("taskDrawer");
  if(!box) return;
  if(!t){ box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  box.innerHTML = "";
  const notes = t.rework_notes || [];
  const detailBox = el("div",{class:"drawer-detail"});
  box.append(
    el("div",{class:"drawer-head"},
      el("span",{class:"st "+t.status},CN[t.status]||t.status),
      el("h3",{},`${t.id} · ${t.title||""}`),
      el("span",{class:"spacer"}),
      el("button",{type:"button",class:"btn btn-sm",onclick:()=>{ taskFilter=""; load(); }},"关闭")),
    el("div",{class:"drawer-grid"},
      el("div",{class:"drawer-block"},
        el("h4",{},"依赖与执行"),
        el("div",{class:"mute",style:"margin-bottom:6px"},`执行者：${whoName(t)||"—"}${t.assigned_name&&t.assigned_worker?"（"+t.assigned_worker+"）":""} · 返工：${t.retry_count}/${t.max_retries}`),
        renderDeps(t.depends_on, taskMap)),
      el("div",{class:"drawer-block"},
        el("h4",{},"错误与返工记录"),
        (t.last_error||notes.length)
          ? el("div",{class:"drawer-note"}, [t.last_error, ...notes].filter(Boolean).join("\n\n"))
          : el("div",{class:"mute"},"暂无错误或返工记录"))),
    detailBox);
  loadTaskDetail(t, detailBox);
}
async function loadTaskDetail(t, box){
  let d;
  try {
    const r = await fetch("/api/task/detail?task="+encodeURIComponent(t.id),
      {headers:{"X-Token":TOKEN}});
    if(!r.ok) return;
    d = await r.json();
  } catch(e){ return; }
  if(taskFilter !== t.id) return;  // drawer moved on while we fetched
  const grid = el("div",{class:"drawer-grid"});
  // Attempts: one row per execution attempt, so retries compare at a glance.
  if(d.attempts?.length){
    const tb = el("tbody",{}, d.attempts.map(a=>el("tr",{},
      el("td",{},"#"+a.no),
      el("td",{class:"mono"},a.model ? modelLabel(a.model) : "—"),
      el("td",{},a.status),
      el("td",{},a.failure_type || "—"),
      el("td",{},a.duration_s!=null ? a.duration_s+"s" : "—"),
      el("td",{class:"mono"},a.final_commit || "—"))));
    grid.append(el("div",{class:"drawer-block"},
      el("h4",{},"尝试记录（换模型重试后可对比）"),
      el("table",{class:"attempts"},
        el("thead",{},el("tr",{},...["#","模型","结果","失败类型","耗时","提交"].map(h=>el("th",{},h)))), tb)));
  }
  // Checkpoints: the latest attempt's worktree commits.
  if(d.checkpoints?.length){
    const canRestore = ["BLOCKED","FAILED","REWORK"].includes(t.status);
    const list = el("div",{class:"ckpt-list"}, d.checkpoints.map(c=>{
      const row = el("div",{class:"ckpt-row"},
        el("span",{class:"mono"},c.short),
        el("span",{class:"ckpt-subj"},c.subject),
        c.final ? el("span",{class:"mergechip done"},"最终提交") : "",
        canRestore ? el("button",{type:"button",class:"btn btn-sm",
          onclick: async ()=>{ if(!confirm(`把任务 ${t.id} 的 worktree 恢复到 ${c.short}？未提交的改动会被拒绝，有提交的改动会保留在分支历史外。`)) return;
            try { await postJSON("/api/task/restore",{task:t.id, sha:c.sha});
              alert("已恢复到 "+c.short+"，可重新运行该任务"); load(); }
            catch(e){ alert("恢复失败："+e.message); } }},"恢复") : "");
      return row; }));
    grid.append(el("div",{class:"drawer-block"},
      el("h4",{},"检查点（最近一次尝试的提交）"),
      list,
      canRestore ? "" : el("div",{class:"mute"},"任务不在阻塞/失败/返工状态时只读")));
  }
  // Steering notes + retry-with-model actions.
  const actions = el("div",{class:"drawer-block"});
  actions.append(el("h4",{},"追加指示（下一次执行时生效）"));
  if(d.notes?.length)
    actions.append(el("div",{class:"mute"},`已排队 ${d.notes.length} 条：`+
      d.notes.map(n=>n.text).join("；")));
  const noteIn = el("textarea",{class:"note-in", rows:"2",
    placeholder:"例如：这个任务只改 src/ 下的文件，不要动测试"});
  actions.append(noteIn, el("div",{class:"row"},
    el("button",{type:"button",class:"btn btn-sm",onclick: async ()=>{
      const text = noteIn.value.trim(); if(!text){ alert("先写指示内容"); return; }
      try { const r = await postJSON("/api/task/note",{task:t.id, text});
        alert(`已排队（共 ${r.queued} 条），下一次执行这个任务时会带上`); load(); }
      catch(e){ alert("提交失败："+e.message); } }},"提交指示")));
  if(["BLOCKED","FAILED"].includes(t.status)){
    const modelIn = el("input",{class:"model-in",
      value: d.model_override || t.assigned_model || "",
      placeholder:"填要换的模型，如 deepseek/deepseek-chat"});
    actions.append(el("h4",{style:"margin-top:12px"},"换个模型重试"),
      el("div",{class:"row"}, modelIn,
        el("button",{type:"button",class:"btn btn-sm primary",onclick: async ()=>{
          const model = modelIn.value.trim(); if(!model){ alert("先填模型"); return; }
          try { const r = await postJSON("/api/task/retry-model",{task:t.id, model});
            alert(`已用 ${model} 重新排队（${r.status}），点「正式开发」继续`); load(); }
          catch(e){ alert("重试失败："+e.message); } }},"换模型重试")));
    if(d.model_override)
      actions.append(el("div",{class:"mute"},`当前覆盖模型：${d.model_override}`));
  }
  if(grid.children.length) box.append(grid);
  box.append(actions);
}
const searchEl = document.getElementById("taskSearch");
if(searchEl) searchEl.oninput = () => { searchQuery = searchEl.value; load(); };
// J/K moves through task rows/cards; Enter opens the highlighted one.
let jkIdx = -1;
function jkTargets(){
  const tbl = document.getElementById("tasks");
  const cards = document.getElementById("cardView");
  const inCards = cards && !cards.hidden && getComputedStyle(cards).display !== "none";
  return [...(inCards ? cards.querySelectorAll(".taskcard") : tbl.querySelectorAll("tr.click"))];
}
function jkPaint(){
  const rows = jkTargets();
  rows.forEach((r,i)=>r.classList.toggle("jk-on", i===jkIdx));
  if(jkIdx >= 0 && rows[jkIdx]) rows[jkIdx].scrollIntoView({block:"nearest"});
}
document.addEventListener("keydown", e=>{
  if(e.metaKey || e.ctrlKey || e.altKey) return;
  const tag = (e.target.tagName || "").toLowerCase();
  if(tag === "input" || tag === "textarea" || tag === "select" || e.target.isContentEditable) return;
  const rows = jkTargets();
  if(e.key === "j" || e.key === "k"){
    if(!rows.length) return;
    jkIdx = e.key === "j" ? Math.min(jkIdx + 1, rows.length - 1) : Math.max(jkIdx - 1, 0);
    jkPaint();
    e.preventDefault();
  } else if(e.key === "Enter" && jkIdx >= 0 && rows[jkIdx]){
    rows[jkIdx].click();
    e.preventDefault();
  }
});
for(const btn of document.querySelectorAll(".details-tabs button[data-dtab]")){
  btn.onclick = () => {
    const k = btn.dataset.dtab;
    for(const b of document.querySelectorAll(".details-tabs button[data-dtab]")){
      const on = b.dataset.dtab === k;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", String(on));
    }
    for(const p of document.querySelectorAll(".dtab-pane")){
      const on = p.id === "pane-"+k;
      p.classList.toggle("on", on);
      p.hidden = !on;
    }
  };
}
const ROLE={manager:AIDT.label("role","manager"),architect:AIDT.label("role","architect"),
  reviewer:AIDT.label("role","reviewer")};
// Same role icons as the board (app.js roleIcon), for the calls table (v10.20).
const ROLE_ICONS = {
  manager: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 22V3"/><path d="M4 4c4-2 8 2 12 0v9c-4 2-8-2-12 0"/></svg>',
  architect: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="2"/><path d="M11 7 5 21M13 7l6 14M8.6 14h6.8"/></svg>',
  developer: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m8 7-5 5 5 5M16 7l5 5-5 5"/></svg>',
  reviewer: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m8.5 12.2 2.4 2.4 4.6-5"/></svg>',
};
function roleIcon(role, letter){
  const s=document.createElement("span");
  s.className="role-ic "+role;
  s.innerHTML=ROLE_ICONS[role]||"";
  // CSS attr() rendering keeps the letter out of the cell's textContent.
  if(letter){ const b=document.createElement("span"); b.className="role-letter"; b.dataset.letter=letter; b.setAttribute("aria-hidden","true"); s.append(b); }
  return s;
}
// Instance letter for badges: developer-a -> "A", developer-b -> "B".
function devLetter(id){
  const m = /^developer-([a-z])$/i.exec(id || "");
  return m ? m[1].toUpperCase() : null;
}
// One role naming everywhere (UI review Top-5 #5): 中文名 + 实例名.
// The calls table recorded the worker id ("developer-a") with no Chinese
// name and no letter badge, so Developer A/B differed by one easily
// missed trailing letter in a truncating column.
function roleLabel(role){
  if((role||"").toLowerCase().startsWith("developer")) return "开发 " + role;
  return ROLE[role] || role || "";
}
// Calls record the worker id ("developer-a"), not the base role.
function roleBase(role){
  const r=(role||"").toLowerCase();
  return r.startsWith("developer") ? "developer" : r;
}
// The project prefix ("aidt-demo:") repeats on every row; the task part
// is what varies. Same rule the task table already uses (id.split(":").pop()).
function shortTaskId(id){ return (id||"").split(":").pop() || "（规划/验收）"; }
const KIND={llm:"",opencode:"OpenCode",direct:"直连"};
const CALLST=AIDT.words.call;
function secs(ms){ if(ms==null) return ""; if(ms<1000) return `${ms} ms`;
  // Same shape as app.js flowSecs (v10.44, Fable 5-11): sub-second stays in
  // ms, under a minute in seconds, longer in minutes + seconds.
  const s=Math.floor(ms/1000); return s<60?`${s} 秒`:`${Math.floor(s/60)} 分 ${s%60} 秒`; }
let callsCache=[], callsLimit=30, callsKey="", callsFailed=false;
function renderCalls(){
  const tb=document.getElementById("calls"); tb.innerHTML="";
  const calls=callsCache;
  // A failed load must not read as "no calls yet": the empty table used
  // to show 暂无记录 for both, so a broken /api/calls looked identical
  // to a project that never ran anything (v10.25).
  if(!calls.length) tb.append(el("tr",{},el("td",{colspan:9,class:"mute"},
    callsFailed ? "用量日志加载失败" : "暂无记录。规划、开发、审核、验收时每次调用模型都会记在这里。")));
  for(const c of calls.slice(0, callsLimit)){
    // 0 / 0 means the executor never reported usage (the store keeps 0 for
    // unmetered), not that the call was free: show a dash, and keep the
    // $0.0000 estimate off the row so totals are not read as complete.
    const unmetered=(c.input_tokens||0)===0 && (c.output_tokens||0)===0;
    const failed=c.status==="FAILED"||c.status==="ERROR";
    // Success reads as a quiet row (small green dot + grey text), not a
    // capsule; failures keep the red capsule (v10.20).
    const statusCell = c.status==="OK"
      ? el("span",{class:"call-ok"},el("span",{class:"call-dot"}),"成功")
      : el("span",{class:"st "+c.status},CALLST[c.status]||c.status);
    const row=el("tr",{class:"click",title:"点击查看完整输入和输出"},
      el("td",{class:"mute aux",style:"white-space:nowrap"},ago(c.created_at)),
      el("td",{title:c.role||""},roleIcon(roleBase(c.role), devLetter(c.role))," ",roleLabel(c.role)+(KIND[c.kind]?` · ${KIND[c.kind]}`:"")),
      el("td",{class:"mono mute modelcol aux",title:c.model||""},c.model||""),
      el("td",{class:"mono",title:c.task_id||""},shortTaskId(c.task_id)),
      el("td",{},statusCell),
      el("td",{class:"num"},unmetered
        ? el("span",{title:"未计量：执行器没有上报这次调用的用量，金额估算不含这类调用"},"—")
        : [`${(c.input_tokens||0).toLocaleString("en-US")} / ${(c.output_tokens||0).toLocaleString("en-US")}`,
            (c.cache_read_tokens>0&&c.input_tokens>0)
              ? el("div",{class:"cachepct"},`缓存 ${Math.round(c.cache_read_tokens/c.input_tokens*100)}%`) : ""]),
      el("td",{class:"num"},(!unmetered && c.cost_usd!=null)
        ? AIDT.fmt.usd(c.cost_usd)
        : el("span",{title:unmetered?"未计量：执行器没有上报这次调用的用量，金额估算不含这类调用":""},"—")),
      el("td",{class:"num"},c.status==="RUNNING"?`${c.elapsed_s??0} 秒…`:(secs(c.duration_ms) || "—")),
      el("td",{class:"mute outprev", title:(failed && c.error_summary)
          ? c.error_summary.summary + (c.error_summary.action ? "\n建议：" + c.error_summary.action : "") : undefined},
        // A failed call leads with the human-readable one-liner (v10.43),
        // kept to a single ellipsized line (UI review 图3/图4): summary,
        // suggested action and the click hint are inline spans; the raw
        // output stays one click away in the modal.
        (failed && c.error_summary)
          ? [el("span",{class:"call-err"},c.error_summary.summary),
             c.error_summary.action ? el("span",{class:"call-err-action"}," · " + c.error_summary.action) : "",
             el("span",{class:"call-view-hint"},"点击查看详情 ›")]
          : summarizeOutput(c.output_preview) || "—"));
    row.onclick=()=>openCall(c.id); tb.append(row);
  }
  // "加载更多" lives under the table, not in a colspan cell: inside the
  // table its centring follows the whole (overflowing) table width and
  // lands right of the visible area (v10.20).
  const moreBox=document.getElementById("callsMore");
  if(moreBox){
    moreBox.innerHTML="";
    if(calls.length > callsLimit){
      // The log can hold hundreds of rows (API cap 500): render a page at a
      // time so the task table above is not drowned by the usage log.
      moreBox.append(el("button",{class:"btn btn-sm",onclick:()=>{ callsLimit += 30; renderCalls(); }},
        `加载更多（还有 ${calls.length - callsLimit} 条）`));
    }
  }
}
async function loadCalls(p){
  const qs=new URLSearchParams(); if(p) qs.set("project",p); if(taskFilter) qs.set("task",taskFilter);
  let r;
  try { r=await fetch("/api/calls?"+qs,{headers:{"X-Token":TOKEN}}); }
  catch(e){ callsFailed=true; callsCache=[]; renderCalls(); return; }
  if(!r.ok){ callsFailed=true; callsCache=[]; renderCalls(); return; }
  callsFailed=false;
  const {calls}=await r.json();
  const key=(p||"")+"|"+taskFilter;
  if(key!==callsKey){ callsKey=key; callsLimit=30; }
  callsCache=calls||[];
  const f=document.getElementById("callFilter"); f.innerHTML="";
  if(taskFilter){ const b=el("button",{class:"btn"},"显示全部"); b.onclick=()=>{taskFilter=""; load();};
    f.append(el("span",{class:"filter-pill"},`只看任务 ${taskFilter}`, b)); }
  else f.append(el("span",{class:"filter-pill",title:"包含所有运行、所有角色的模型调用"},
    "全部历史 · 用量日志（所有角色）"));
  renderCalls();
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
  document.getElementById("callTitle").textContent=`${roleLabel(c.role)} · ${c.model||""} · ${CALLST[c.status]||c.status}${c.task_id?" · "+c.task_id:""}`;
  document.getElementById("callIn").textContent=c.input_text||"（空）";
  // A failed call leads with the human-readable one-liner (v10.43);
  // the raw output follows unchanged below it.
  const es = c.error_summary;
  document.getElementById("callOut").textContent =
    (es ? es.summary + "\n" + (es.action || "") + "\n\n" : "") + (c.output_text||"（空）");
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
    .filter(x=>!x.disabled && x.offsetParent!==null);
  if(!f.length) return;
  const first=f[0], last=f[f.length-1];
  if(e.shiftKey && (document.activeElement===first || !box.contains(document.activeElement))){ e.preventDefault(); last.focus(); }
  else if(!e.shiftKey && (document.activeElement===last || !box.contains(document.activeElement))){ e.preventDefault(); first.focus(); }
});
document.addEventListener("focusin",e=>{
  const box=document.getElementById("callBox");
  if(box.classList.contains("on") && !box.contains(e.target)) document.getElementById("closeCall").focus();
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
  if(IN_IFRAME){
    sseOpen = true;
    window.addEventListener("message",e=>{
      if(e.origin!==location.origin || !e.data) return;
      if(e.data.type==="aidt-change" && isPageVisible()) load();
      if(e.data.type==="aidt-project"){
        const next = e.data.project || "";
        const sel = document.getElementById("project");
        if(sel.value !== next){
          sel.value = next; taskFilter = "";
          const u = new URL(location.href); u.searchParams.delete("run");
          history.replaceState(null,"",u);
          load();
        }
      }
      if(e.data.type==="aidt-task"){
        const sel = document.getElementById("project");
        if(e.data.project && sel.value !== e.data.project) sel.value = e.data.project;
        taskFilter = e.data.task || "";
        load();
      }
    });
    return;
  }
  if(!window.EventSource) return;
  const t=new URLSearchParams(location.search).get("token")||"";
  const es=new EventSource("/api/events/stream?token="+encodeURIComponent(t));
  es.onopen=()=>{ sseOpen=true; };
  es.onerror=()=>{ sseOpen=false; };
  let timer=null;
  es.addEventListener("change",()=>{
    if(timer) return;
    timer=setTimeout(()=>{ timer=null; if(isPageVisible()) load(); },300);
  });
}
document.addEventListener("visibilitychange",()=>{ if(isPageVisible()) load(); });
connectEvents();
load();
setInterval(()=>{
  if(!isPageVisible()) return;
  const period = (sseOpen || IN_IFRAME) ? 30000 : 5000;
  if(Date.now() - lastLoadAt >= period) load();
}, 1000);
