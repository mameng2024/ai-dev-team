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
let S = null, cfg = null, dirty = false;
const fbOpen = new Set();  // agent ids whose (empty) fallback editor was opened

async function api(path, body) {
  const opt = body === undefined ? {headers:{"X-Token":TOKEN}}
    : {method:"POST", headers:{"X-Token":TOKEN,"Content-Type":"application/json"}, body:JSON.stringify(body)};
  const r = await fetch(path, opt); const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.status); return j;
}
function toast(msg){ const t=document.getElementById("toast"); t.textContent=msg; t.style.display="block";
  clearTimeout(t._h); t._h=setTimeout(()=>t.style.display="none",2600); }
function el(tag, attrs={}, ...kids){ const e=document.createElement(tag);
  for (const [k,v] of Object.entries(attrs)) { if(k.startsWith("on")) e.addEventListener(k.slice(2),v);
    else if(k==="class") e.className=v; else if(v!==undefined && v!==null) e.setAttribute(k,v); }
  for (const k of kids.flat()) e.append(k?.nodeType ? k : document.createTextNode(k ?? "")); return e; }
const ROLE_CN = AIDT.words.roleHint;
function modelLabel(m){ const s=(m||"").replace(/^openrouter\//,""); return s.split("/").pop()||s; }

// ---- executor wording follows the agent's current executor (v10.20) ----
// The old subtitle hard-coded "(经 OpenCode)" for every Developer, and the
// executor hint fell through to "由程序直接调用模型 API" for omp — which
// is a CLI executor (executors/omp.py runs the oh-my-pi binary in the
// task worktree), not a direct API call. The executor now lives only in
// its own line under the executor row (executorBlurb); the subtitle
// carries just the role description (v10.44, Fable 3-3).
function executorBlurb(name){
  return {opencode:"通过 OpenCode CLI 在 worktree 里执行；模型来自 OpenCode 的厂商与内置免费模型",
          omp:"通过 oh-my-pi CLI 在 worktree 里执行；模型来自 omp 自身的厂商配置",
          direct:"一次调用交活、失败只回报错尾巴修复，适合规格明确的小任务",
          llm:"由程序直接调用模型 API"}[name||"llm"]
    || "由程序直接调用模型 API";
}

// Long model ids used to be cut silently by the text input: no ellipsis,
// tail hidden, no way to tell the id was longer than the box. The input
// now shows a middle-ellipsised display value that keeps the tail (the
// distinctive part) when it is not being edited; the real id lives in
// a.model and is restored on focus. Hover (title) always shows the full id.
let _measureCtx = null;
function middleEllipsis(text, maxW, font){
  if(!text) return text;
  _measureCtx = _measureCtx || document.createElement("canvas").getContext("2d");
  _measureCtx.font = font;
  if(_measureCtx.measureText(text).width <= maxW) return text;
  const ell = "…";
  const slash = text.lastIndexOf("/");
  let head = slash > 0 ? text.slice(0, slash) : text;
  const tail = slash > 0 ? text.slice(slash) : "";
  while(head.length > 1 && _measureCtx.measureText(head + ell + tail).width > maxW)
    head = head.slice(0, -1);
  if(_measureCtx.measureText(head + ell + tail).width <= maxW) return head + ell + tail;
  let t = tail;
  while(t.length > 1 && _measureCtx.measureText(ell + t).width > maxW) t = t.slice(1);
  return ell + t;
}
function applyModelDisplay(input, model){
  if(!input || document.activeElement === input) return;
  const style = getComputedStyle(input);
  const pad = parseFloat(style.paddingLeft || 0) + parseFloat(style.paddingRight || 0);
  input.value = middleEllipsis(model || "", Math.max(40, input.clientWidth - pad), style.font);
}
async function loadLive(){
  if(!isPageVisible()) return;
  const card=document.getElementById("liveCard"), box=document.getElementById("liveModels");
  if(!card || !box) return;
  try{
    const f=await api("/api/flow"), seen=new Set(), items=[];
    const add=(role,m)=>{ if(!m) return; const key=role+":"+m; if(seen.has(key)) return; seen.add(key);
      items.push(el("span",{class:"livechip",title:role+" · "+m},role+" · "+modelLabel(m))); };
    const names={manager:"Manager",architect:"Architect",developer:"Developer",reviewer:"Reviewer"};
    for(const [r,info] of Object.entries(f.roles||{})){
      if(info.thinking) add(names[r]||r, info.model);
      if(r==="developer") for(const a of info.active||[]) add("Developer", a.model);
    }
    box.replaceChildren(...items); card.style.display=items.length?"":"none";
  } catch(e){ card.style.display="none"; }
}

function allModels(){ const s=new Set();
  for (const a of Object.values(cfg.agents||{})) { s.add(a.model); (a.fallbacks||[]).forEach(f=>s.add(f)); }
  Object.values(cfg.developer_routing||{}).forEach(m=>s.add(m)); return [...s].filter(Boolean).sort(); }
function refreshDatalist(){ const d=document.getElementById("models"); d.innerHTML="";
  allModels().forEach(m=>d.append(el("option",{value:m}))); }
function setDirty(v){ dirty=v; const b=document.getElementById("previewDiff"); if(b) b.disabled=!v; }
// Changes save themselves: once the config checks out, ~0.8 s after the last edit.
// The first save of a page visit backs up the old file; later ones don't, so backups don't pile up.
let backedUp=false, saving=false;
function saveState(text, cls){ const t=document.getElementById("saveStateTop"); if(t){ t.textContent=text; t.className=cls||"hint"; } }
async function refreshDiff(){
  const wrap=document.getElementById("diffWrap"), pre=document.getElementById("cfgDiff");
  if(!wrap || !pre) return;
  try{ const r=await api("/api/diff",{config:cfg}); pre.textContent=r.diff||"（没有变更）"; }
  catch(e){ pre.textContent="无法生成差异："+e.message; }
}
async function refreshBackups(){
  const btn=document.getElementById("restoreBackup");
  if(!btn) return;
  try{
    const r=await api("/api/backups");
    const latest=(r.backups||[])[0];
    btn.hidden = !latest;
    btn.dataset.name = latest ? latest.name : "";
  }catch(e){ btn.hidden = true; }
}
async function autoSave(){
  if(!dirty || saving) return; saving=true; saveState("保存中…");
  try{ const r=await api("/api/save",{config:cfg, backup:!backedUp}); backedUp=true;
    S={...r, config:r.config}; setDirty(false);
    const dw=document.getElementById("diffWrap"); if(dw) dw.hidden=true;
    refreshBackups();
    saveState("✓ 已自动保存 "+new Date().toLocaleTimeString("zh-CN",{hour12:false})); }
  catch(e){ saveState("✕ 保存失败："+e.message,"err"); }
  finally{ saving=false; if(dirty) validateSoon(); } }
function changed(){ setDirty(true); refreshDatalist();
  const dw=document.getElementById("diffWrap"); if(dw && !dw.hidden && dw.open) refreshDiff();
  validateSoon(); }

let vt=null;
function validateSoon(){ clearTimeout(vt); vt=setTimeout(async()=>{
  try { const r=await api("/api/validate",{config:cfg}); renderChecks(r.errors,r.warnings);
    if(r.errors.length){ if(dirty) saveState("✕ 有错误，修改还没保存","err"); }
    else await autoSave(); }
  catch(e){ renderChecks([e.message],[]); } },800); }
let extraChecks=[];
// Some findings the validator files as warnings actually block work outright
// (a used provider has no key, the OpenCode provider entry is missing so
// Developer calls fail, a local router is down so its roles cannot run).
// They render at error severity here — display only; the save flow still
// treats them as warnings so the config stays editable while they are fixed.
function isBlockingCheck(msg){
  return /还没有设置|将无法运行|调用会失败/.test(msg || "");
}
function renderChecks(errors, warnings){
  const ul=document.getElementById("checks"); ul.innerHTML="";
  const seen=new Set(); let shown=0;
  const add=(cls, text)=>{ if(!text || seen.has(text)) return; seen.add(text); shown++;
    // Bare ✕ / ! glyphs read as stray punctuation; the severity is a
    // badge disc instead (v10.44, Fable 2-2).
    // Text and badge on one baseline: with the mark inline and the row a plain
    // block, the disc's fixed height changed the line box on every row that has
    // one, so a badge row sat lower than its neighbours and the "!" drifted off
    // the text's first line. A two-column row (mark column, text column) puts the
    // disc against the first line whatever the line height or text size.
    const mark=el("span",{class:"check-mark"}, el("span",{class:"check-badge "+cls}, cls === "err" ? "✕" : "!"));
    const body=el("span",{class:"check-text"}, text);
    const li=el("li",{class:cls}, mark, body);
    // A check that names its own fix should carry the fix: the OpenCode
    // provider warning used to send the user hunting for the one-click
    // write button in the executor section below.
    if(/opencode\.json/.test(text)){
      const acts=el("span",{class:"btn-group check-acts"});
      const m=text.match(/provider（(.+?)）/);
      const row=m ? (EXECFG?.needed || []).find(n=>n.provider===m[1] && !n.present) : null;
      if(row){
        acts.append(el("button",{class:"btn-sm",onclick:async()=>{
          try{ EXECFG=await api("/api/opencode-config",{config:cfg, provider:row.provider});
            toast("✓ 已写入 opencode.json"); renderExecutors(); validateSoon(); }
          catch(e){ toast("✕ "+e.message); } }},"一键写入 opencode.json"));
      }
      acts.append(el("button",{class:"btn-sm",onclick:()=>{
        document.getElementById("sec-executors")?.scrollIntoView({behavior:"smooth",block:"start"});
      }},"去执行器区"));
      body.append(acts);
    }
    ul.append(li); };
  // Router-down summary: one amber link row per down router that scrolls
  // to the router card. The red flag lives only on the card itself, not
  // twice (Opus ②-1). Only "→ 查看" is a link (v10.47, Fable 3-4): the
  // body text reads like every other check row.
  const addAnchor=(x)=>{ if(seen.has(x.text)) return; seen.add(x.text); shown++;
    const a=el("a",{href:"#"+x.anchor, onclick:(e)=>{ e.preventDefault();
      document.getElementById(x.anchor)?.scrollIntoView({behavior:"smooth", block:"start"}); }},
      "→ 查看");
    ul.append(el("li",{class:"warn"},
      el("span",{class:"check-mark"}, el("span",{class:"check-badge warn"},"!")),
      el("span",{class:"check-text"}, document.createTextNode(x.text + " "), a))); };
  // Severity groups, red before yellow (v10.47, Fable 3-3): the old code
  // rendered warnings in their own order, so a plain warning could sit
  // above later warnings promoted to error severity, and the router-down
  // rows appended last — the list read yellow, red×5, yellow. Bucketing
  // keeps first-seen-wins dedup (an error still wins over a same-text
  // warning) and the within-group order (errors, warnings, extraChecks).
  const errs=[], warns=[];
  (errors||[]).forEach(e=>errs.push({cls:"err", text:e}));
  (warnings||[]).forEach(w=>{ const c=isBlockingCheck(w)?"err":"warn";
    (c==="err"?errs:warns).push({cls:c, text:w}); });
  extraChecks.forEach(x=>{
    if(x && x.anchor){ warns.push({anchor:x}); return; }
    const t = typeof x === "string" ? x : x.text;
    const c = typeof x === "string" ? "warn" : (x.cls || "warn");
    (c==="err"?errs:warns).push({cls:c, text:t}); });
  errs.forEach(r=>add(r.cls, r.text));
  warns.forEach(r=> r.anchor ? addAnchor(r.anchor) : add(r.cls, r.text));
  if(!shown) ul.append(el("li",{class:"ok"},"✓ 配置有效"));
}

// ---- local router services (9Router etc.): status card + probe ----
function isLocalBase(base){ if(!base) return false;
  try { const h=new URL(base).hostname; return h==="127.0.0.1"||h==="localhost"||h==="::1"; }
  catch(e){ return false; } }
function routerGroups(){
  const groups=new Map();
  for (const [name,p] of Object.entries(cfg.providers||{})) {
    if(!isLocalBase(p.api_base)) continue;
    const key=(p.api_base||"")+"|"+(p.api_key_env||"");
    if(!groups.has(key)) groups.set(key,{names:[], base:p.api_base, keyEnv:p.api_key_env});
    groups.get(key).names.push(name);
  }
  return [...groups.values()];
}
function providerSiblings(name){
  const p=(cfg.providers||{})[name]; if(!p) return [name];
  return Object.entries(cfg.providers||{})
    .filter(([,q])=>q.api_base===p.api_base && q.api_key_env===p.api_key_env)
    .map(([n])=>n);
}
// Bumped on every renderRouterCards() run: probe closures from an older
// render (including their pending auto-retry timers) must not touch the
// DOM or the check list once a newer render exists.
let routerGen=0;
async function renderRouterCards(){
  const wrap=document.getElementById("routerCards"); if(!wrap) return;
  const groups=routerGroups();
  wrap.innerHTML="";
  extraChecks=[];
  const gen=++routerGen;
  for (const g of groups) {
    const first=g.names[0];
    const k=(S.keys||{})[first]||{};
    const hasKey=k.source==="env"||k.source==="file";
    // "Used" means actually referenced: an agent's provider, a model id or
    // fallback carrying the provider's prefix, or a complexity-route model.
    // A router nobody references is an option, not an outage (see below).
    const usedBy=[];
    const refsName=(s)=>g.names.some(n=>String(s||"").startsWith(n+"/"));
    for (const [id,a] of Object.entries(cfg.agents||{})) {
      if(g.names.includes(a.provider) || refsName(a.model)
         || (a.fallbacks||[]).some(refsName)) usedBy.push(id);
    }
    for (const [k,m] of Object.entries(cfg.developer_routing||{}))
      if(refsName(m)) usedBy.push("复杂度路由 "+k);
    const card=el("div",{class:"card", id:"router-card-"+first});
    const status=el("span",{class:"hint"},"检测中…");
    const dot=el("span",{class:"sdot"});
    const steps=el("ul",{class:"router-steps"});
    // This group's line in the check list lives in extraChecks and must
    // track the LATEST probe result — a failure adds it, a later success
    // removes it — so the checks and this card can never disagree. The
    // check-list entry is only a short summary link to this card; the red
    // flag lives on the card's own status line, not twice (Opus ②-1).
    const downSummary=usedBy.length ? `${g.names.join(" / ")} 未连接` : null;
    const syncDownCheck=(down)=>{
      if(!downSummary) return;
      const i=extraChecks.findIndex(x=>x.anchor===card.id);
      if(down && i<0){ extraChecks.push({anchor:card.id, text:downSummary});
        renderChecks(S.errors||[], S.warnings||[]); }
      if(!down && i>=0){ extraChecks.splice(i,1);
        renderChecks(S.errors||[], S.warnings||[]); }
    };
    // A local service that is still starting when the page loads gets a
    // few automatic retries instead of pinning the first failure on
    // screen until the user happens to click 重新检测.
    let retries=0, retryTimer=null;
    const probe=async(manual)=>{
      if(gen!==routerGen) return;
      if(retryTimer){ clearTimeout(retryTimer); retryTimer=null; }
      if(manual) retries=0;
      status.textContent="检测中…";
      try {
        const r=await api("/api/router-status?provider="+encodeURIComponent(first)
                          +(manual?"&refresh=1":""));
        if(gen!==routerGen) return;
        const map={ok:["ok","已连接"+(r.models!=null?` · ${r.models} 个模型可用`:"")],
                   unreachable:["err","未连接（服务未启动或地址不对）"],
                   auth:["err","Key 被拒绝（401/403）"],
                   no_key:["warn","还没有设置 Key"],
                   error:["err","检测失败"], unknown_provider:["err","厂商不存在"]};
        // A transient failure is one unconfirmed probe, not a down vendor:
        // show it as "unstable" (warn) and let the auto-retry confirm it
        // instead of pinning "未连接" on screen.
        const [cls,text]= r.transient ? ["warn","连接不稳定（正在重试）"]
                                      : (map[r.status]||["err","检测失败"]);
        dot.className="sdot "+cls; status.textContent=text;
        status.className = cls==="ok" ? "ok" : (cls==="warn" ? "warn" : "err");
        steps.innerHTML="";
        const step=(done,label)=>{ const li=el("li",{class:done?"done":"todo"});
          const ic=el("span",{class:"step-ic"});
          ic.innerHTML = done
            ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m8.5 12.2 2.4 2.4 4.6-5"/></svg>'
            : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/></svg>';
          li.append(ic, label); steps.append(li); };
        // The Key step duplicated the Key row below it (same env name,
        // same set/unset state), so the steps start at the service itself
        // (v10.44, Fable 2-3).
        step(r.status==="ok","启动本地服务并保持连接");
        step(r.status==="ok" && (r.models==null || r.models>0),"在服务控制台里添加模型");
        syncDownCheck(r.status!=="ok" && !r.transient);
        if(r.status==="ok") retries=0;
        else if(retries<3){ retries++;
          retryTimer=setTimeout(()=>probe(),3000); }
        const consoleBtn=card.querySelector("[data-console]");
        if(consoleBtn && r.console_url){ consoleBtn.href=r.console_url; consoleBtn.style.display=""; }
      } catch(e){ dot.className="sdot err"; status.textContent="检测失败："+e.message; }
    };
    const lower=[
      el("div",{class:"kv"},el("span",{class:"hint"},"服务地址"),el("span",{class:"mono"},g.base)),
      el("div",{class:"kv"},el("span",{class:"hint"},"Key（"+g.keyEnv+"）"),
        hasKey?el("span",{class:"ok"},"已保存"):el("span",{class:"warn"},"✕ 未设置，在下方厂商表里填写")),
      el("div",{class:"row"},status),
      steps];
    card.append(
      el("div",{class:"title"},dot,el("b",{title:g.names.join(" / ")},g.names.join(" / ")),el("span",{class:"hint"},"本地路由服务"),
        el("span",{style:"flex:1"}),
        el("a",{href:"#",target:"_blank",rel:"noopener","data-console":"",style:"text-decoration:none;display:none"},
          el("button",{class:"btn-sm",type:"button"},"打开控制台")),
        el("button",{class:"btn-sm",onclick:()=>probe(true)},"重新检测")));
    if(usedBy.length){
      card.append(...lower);
      probe();
    } else {
      // Unreferenced router: neutral "not enabled", folded away, and never
      // probed on load — an unused local service being down is not an error
      // and must not paint the top of the settings page red.
      dot.className="sdot";
      status.textContent="未启用：没有任何角色或路由在使用这个服务";
      status.className="hint";
      const det=el("details",{class:"router-idle"},
        el("summary",{},"未启用（没有角色或路由在使用，点开查看）"), ...lower);
      card.append(det);
    }
    wrap.append(card);
  }
}

async function testModel(model, reasoning, out, executor){
  const exec=executor||"llm";
  if(exec==="opencode" || exec==="omp"){
    // LiteLLM cannot call a CLI executor's models, so the test is a
    // membership check against the executor's own model list — a completion
    // here would always fail and misreport a good model as broken.
    out.className="result"; out.textContent="正在核对模型在不在执行器的列表里… "+model;
    try { const r=await api("/api/test-executor",{config:cfg, executor:exec, model});
      if(r.ok){ out.className="result ok"; out.textContent=`✓ ${model} 在${exec==="opencode"?" OpenCode":" omp"} 的模型列表里`; }
      else { out.className="result err"; out.textContent=`✕ ${model} · ${r.detail||"不在执行器的模型列表里"}`; } }
    catch(e){ out.className="result err"; out.textContent="✕ "+e.message; }
    return;
  }
  out.className="result"; out.textContent="测试中… "+model;
  try { const r=await api("/api/test",{config:cfg, model, reasoning});
    if(r.ok){ out.className="result ok"; out.textContent=`✓ ${model}  ${r.latency_ms} ms  入 ${r.input_tokens} / 出 ${r.output_tokens} 令牌`; }
    else { out.className="result err";
      const CAUSE=AIDT.words.testCause;
      out.textContent=`✕ ${model} · ${CAUSE[r.cause]||"调用失败"}`
        + (r.hint?`\n${r.hint}`:"") + `\n${r.error}`; } }
  catch(e){ out.className="result err"; out.textContent="✕ "+e.message; }
}

// ---- non-OpenRouter providers: live model lists from the provider itself ----
// The server fetches <api_base>/models (same request the provider probe
// makes); results are cached per page visit, failures only briefly, so a
// key pasted a moment later is retried instead of serving a stale error.
let PROV_MODELS={}, PROV_LOADING={};
function provModelsKey(prov, exec){ return prov+"|"+(exec||"llm"); }
function loadProviderModels(prov, exec){
  // The list belongs to the executor, not just the provider name: the same
  // "openrouter" means the /models endpoint for direct, the OpenCode CLI's
  // view for opencode, and omp's own config for omp. The cache key carries
  // both, so switching executors never serves the other one's list.
  const key=provModelsKey(prov, exec);
  const hit=PROV_MODELS[key];
  if(hit && (hit.status==="ok" || Date.now()-hit.at<20000)) return Promise.resolve(hit);
  if(!PROV_LOADING[key])
    PROV_LOADING[key]=api("/api/provider-models?provider="+encodeURIComponent(prov)
        +"&executor="+encodeURIComponent(exec||"llm"))
      .then(r=>{ PROV_MODELS[key]={status:r.status||"error", models:r.models||[],
                                    detail:r.detail||"", at:Date.now()}; })
      .catch(e=>{ PROV_MODELS[key]={status:"error", models:[], detail:e.message, at:Date.now()}; })
      .then(()=>{ delete PROV_LOADING[key]; return PROV_MODELS[key]; });
  return PROV_LOADING[key];
}
function provModelsEntry(prov, exec){ return PROV_MODELS[provModelsKey(prov, exec)]; }
const PROV_STATUS_CN={no_key:"还没有设置这个厂商的 API Key", unreachable:"连不上这个厂商的接口",
  auth:"这个厂商拒绝了请求（Key 可能不对或没有权限）", unknown_provider:"配置里没有这个厂商",
  error:"读取模型列表失败"};
function provFailText(res){
  return (PROV_STATUS_CN[res.status]||"读取模型列表失败") + (res.detail?`（${res.detail}）`:"");
}
// Config ids are "<provider>/<id the provider knows>", minus the provider's
// model_prefix: the prefix is prepended again at call time, so an online id
// that already carries it (a router's "cbai/..." ids) must not double it.
function onlineModelId(prov, rawId){
  const pfx=(cfg.providers[prov]||{}).model_prefix||"";
  const rest=pfx && rawId.startsWith(pfx) ? rawId.slice(pfx.length) : rawId;
  return prov+"/"+rest;
}
const NON_CHAT_MODEL=/embedding|rerank|image|tts|whisper|audio|moderation|video/;
function flagshipScore(id){
  const base=id.split("/").pop().toLowerCase();
  let s=0;
  for(const [word,pts] of [["ultra",40],["max",35],["pro",30],["flagship",30],
                            ["plus",25],["turbo",15],["mini",-20],["lite",-15],
                            ["small",-15],["nano",-25]])
    if(new RegExp(`(^|[^a-z0-9])${word}([^a-z0-9]|$)`).test(base)) s+=pts;
  let ver=0;
  for(const m of base.matchAll(/\d+(?:\.\d+)?/g)) ver=Math.max(ver, parseFloat(m[0]));
  return s+Math.min(ver,10)*3;
}
// Best chat model from one provider's live list: models other roles already
// use on this provider first (they are known to work here), then flagships.
// OpenCode's free models rotate weekly and some retain prompts to improve
// the model while free; the Console models page lists deepseek-v4.1-flash-free,
// hy4-flash-free and mimo-v2.6-flash-free as zero-retention, so prefer those
// when they are actually in the live list. The preference only applies when
// the id is present, so a rotated-away model simply stops being preferred.
const OPENCODE_ZERO_RETENTION=new Set(["opencode/deepseek-v4.1-flash-free","opencode/hy4-flash-free","opencode/mimo-v2.6-flash-free"]);
function pickProviderRecommendation(prov, models, used){
  const ids=models.map(m=>onlineModelId(prov, m.id)).filter(id=>!NON_CHAT_MODEL.test(id));
  if(!ids.length) return null;
  const zr=prov==="opencode" ? (id=>OPENCODE_ZERO_RETENTION.has(id)?1:0) : ()=>0;
  ids.sort((x,y)=>((used.has(y)?1:0)-(used.has(x)?1:0)) || (zr(y)-zr(x)) || (flagshipScore(y)-flagshipScore(x)));
  return ids[0];
}

// One click: the strongest model that suits this role's output needs —
// OpenRouter picks from its free catalog; other providers pick from their
// own live model list, staying on the same provider. The provider dropdown
// is the authority: the model field may still hold the previous provider's
// id right after the user switches provider.
async function applyRecommended(a, out){
  const role=(a.role||"").toUpperCase();
  const prov=a.provider||(a.model||"").split("/")[0];
  if(!isOpenRouter(prov)){
    out.className="result"; out.textContent=`正在读取 ${prov} 的在线模型列表…`;
    const res=await loadProviderModels(prov, a.executor||"llm");
    if(res.status!=="ok"){
      // Human words in UI type; the raw failure stays one click away in
      // "详情" instead of being pasted into the sentence (3-1).
      out.className="hint err";
      out.innerHTML="";
      out.append(document.createTextNode(`${prov} 未连接，暂时拉不到模型列表，可直接输入模型 ID`));
      const det=el("details",{},el("summary",{},"详情"),el("div",{class:"result"},provFailText(res)));
      out.append(det);
      return;
    }
    const used=new Set();
    for(const other of Object.values(cfg.agents||{})) if(other!==a && other.model) used.add(other.model);
    Object.values(cfg.developer_routing||{}).forEach(m=>{ if(m) used.add(m); });
    const hit=pickProviderRecommendation(prov, res.models, used);
    if(!hit){
      out.className="hint err";
      out.textContent=`${prov} 的在线列表里没有可用的对话模型，请直接输入 ID`;
      return;
    }
    a.model=hit; a.provider=prov; changed();
    // Toast before renderAll: the toast is the visible confirmation, and it
    // must survive even if a later re-render trips over something unrelated.
    toast(`已套用推荐模型 ${hit}（来自 ${prov} 在线列表）`);
    renderAll();
    out.className="result ok"; out.textContent=`✓ 已套用推荐模型 ${hit}（来自 ${prov} 在线列表）`;
    return;
  }
  out.className="result"; out.textContent="正在挑选推荐模型…";
  const all=await loadCatalog();
  const hit=all.find(m=>m.free && suits(m, role));
  if(!hit){ out.className="result err"; out.textContent="没有可用的免费模型（检查网络或稍后再试）"; return; }
  a.model=hit.id; a.provider="openrouter"; changed(); renderAll();
  out.className="result ok"; out.textContent=`✓ 已套用推荐模型 ${hit.id}`;
  toast("已套用推荐模型");
}

// ---- model picker: click a main-model box -> free models first, strongest first ----
let CATALOG=null, CATALOG_ERR="";
async function loadCatalog(){
  if(CATALOG) return CATALOG;
  try { const r=await api("/api/model-catalog"); CATALOG=r.models||[]; CATALOG_ERR=r.error||""; }
  catch(e){ CATALOG=[]; CATALOG_ERR=e.message; }
  return CATALOG;
}
function isOpenRouter(prov){ const p=(cfg.providers||{})[prov]||{};
  return prov==="openrouter" || String(p.api_base||"").includes("openrouter.ai"); }
function suits(m, role){ return role==="DEVELOPER" ? m.tools : m.json; }
function fmtCtx(n){ return n>=1e6 ? (n/1e6).toFixed(n%1e6?1:0)+"M" : Math.round(n/1000)+"K"; }
function fmtPrice(m){ if(m.price_in==null) return "";
  const f=x=>"$"+(x<1?x.toFixed(2):x.toFixed(x<10?2:1));
  return (m.free ? (m.twin?"付费版 ":"") : "") + f(m.price_in)+" / "+f(m.price_out)+" 每百万令牌"; }
let openPicker=null;
function closePicker(){ if(openPicker){ openPicker.remove(); openPicker=null; } }
document.addEventListener("mousedown", e=>{ if(openPicker && !openPicker.contains(e.target) && !openPicker._input.contains(e.target)) closePicker(); });
window.addEventListener("resize", closePicker);
// A resize changes how much of a model id fits: re-ellipsise the display values.
window.addEventListener("resize", ()=>{
  document.querySelectorAll("#agents input.model").forEach(inp=>applyModelDisplay(inp, inp.title));
});
function positionPicker(box, input){
  const r=input.getBoundingClientRect();
  const maxW=Math.max(240, window.innerWidth-24);
  const w=Math.min(Math.max(r.width, 420), maxW);
  const left=Math.max(12, Math.min(r.left+window.scrollX, window.scrollX+window.innerWidth-w-12));
  const spaceBelow=window.innerHeight-r.bottom-12;
  const maxH=Math.max(180, Math.min(360, spaceBelow>200 ? spaceBelow : r.top-12));
  box.style.width=w+"px";
  box.style.left=left+"px";
  box.style.maxHeight=maxH+"px";
  if(spaceBelow<200 && r.top>240){
    box.style.top=Math.max(8, r.top+window.scrollY-Math.min(maxH, box.scrollHeight||maxH)-4)+"px";
  } else {
    box.style.top=(r.bottom+window.scrollY+4)+"px";
  }
}
function attachPicker(input, roleFn, provFn, set, onProv, execFn){
  const moveActive=(delta)=>{
    if(!openPicker || openPicker._input!==input) return;
    const items=[...openPicker.querySelectorAll(".pi[data-val]")];
    if(!items.length) return;
    let idx=items.findIndex(x=>x.classList.contains("active"));
    if(idx>=0) items[idx].classList.remove("active");
    idx = idx<0 ? (delta>0?0:items.length-1) : (idx+delta+items.length)%items.length;
    items[idx].classList.add("active");
    items[idx].scrollIntoView({block:"nearest"});
  };
  const show=async(typed)=>{
    const role=roleFn(), prov=provFn(), exec=(execFn||(()=> "llm"))();
    if(!openPicker || openPicker._input!==input){ closePicker();
      const box=el("div",{class:"picker"}); box._input=input; document.body.append(box); openPicker=box; }
    const box=openPicker;
    positionPicker(box, input);
    if(typed===true) box._q=input.value.trim().toLowerCase(); else if(typed===false) box._q="";
    const q=box._q||"";
    const pick=v=>{ input.value=v; set(v); closePicker(); };
    box.innerHTML="";
    if(!isOpenRouter(prov)){
      // Providers that share one service (same base + key env, e.g. the 9Router
      // namespaces) are shown as groups; picking a sibling's model switches the
      // agent's provider to that sibling. Each group leads with the provider's
      // live /models list; config models the live list does not know stay
      // reachable in a "配置里已用过" group below it, and a failed fetch
      // explains itself instead of leaving a blank box.
      const sibs=providerSiblings(prov);
      const ordered=[prov, ...sibs.filter(s=>s!==prov)];
      // An OpenCode executor runs any model OpenCode knows (its built-in
      // free list plus every provider in opencode.json) as well as any
      // model the selected provider serves: always show the opencode
      // group too, so a developer lists the selected provider's full
      // models (e.g. 9router's live list) next to the built-ins instead
      // of needing them hand-added to opencode.json to be seen. Picking
      // a model from the other group switches the provider, as with
      // siblings above.
      if(exec==="opencode" && !ordered.includes("opencode")) ordered.push("opencode");
      const rowFor=(s,m,meta)=>el("div",{class:"pi"+(m===input.value?" cur":""),"data-val":m,
        onmousedown:e=>{e.preventDefault(); pick(m); if(s!==prov && onProv) onProv(s);}},
        el("span",{class:"id"},m), meta?el("div",{class:"meta"},meta):"");
      const matchQ=m=>!q || m.toLowerCase().includes(q);
      let pending=false;
      for (const s of ordered) {
        const res=provModelsEntry(s, exec);
        const pfx=(cfg.providers[s]||{}).model_prefix;
        // The opencode group always gets its header: with a single provider
        // and no namespace there would be none, and the header is what says
        // these models are OpenCode's built-in free ones.
        const secLabel=s==="opencode" ? "opencode · 内置免费"
          : s+(pfx?` · 命名空间 ${String(pfx).replace(/\/$/,"")}`:"");
        if(ordered.length>1 || pfx || s==="opencode")
          box.append(el("div",{class:"sec"},secLabel));
        const usedHere=allModels().filter(m=>m.startsWith(s+"/"));
        if(!res){
          pending=true;
          box.append(el("div",{class:"sec"},`正在读取 ${s} 的在线模型列表…`));
          usedHere.filter(matchQ).forEach(m=>box.append(rowFor(s,m)));
          continue;
        }
        if(res.status==="ok"){
          const onlineSet=new Set(res.models.map(m=>onlineModelId(s,m.id)));
          const online=res.models.map(m=>({full:onlineModelId(s,m.id), name:m.name||""}))
            .filter(o=>matchQ(o.full) || (o.name && o.name.toLowerCase().includes(q)));
          online.forEach(o=>box.append(rowFor(s,o.full,s==="opencode"?"免费":o.name)));
          const leftover=usedHere.filter(m=>!onlineSet.has(m) && matchQ(m));
          if(leftover.length){
            box.append(el("div",{class:"sec"},"配置里已用过（不在在线列表）"));
            leftover.forEach(m=>box.append(rowFor(s,m)));
          }
          if(!online.length && !leftover.length)
            box.append(el("div",{class:"pi meta"},"没有匹配的模型；可以直接输入 ID"));
        } else {
          box.append(el("div",{class:"sec err",title:provFailText(res)},`${s} 的在线列表拉不到，可直接输入模型 ID`));
          const shown=usedHere.filter(matchQ);
          if(shown.length) box.append(el("div",{class:"sec"},"配置里已用过"));
          shown.forEach(m=>box.append(rowFor(s,m)));
          if(!shown.length) box.append(el("div",{class:"pi meta"},"可以直接输入 ID"));
        }
      }
      if(pending)
        Promise.all(ordered.map(s=>loadProviderModels(s, exec)))
          .then(()=>{ if(openPicker===box) show(); });
      positionPicker(box, input);
      return;
    }
    box.append(el("div",{class:"sec"},"加载 OpenRouter 模型列表…"));
    const all=await loadCatalog(); if(openPicker!==box) return;
    box.innerHTML="";
    if(CATALOG_ERR) box.append(el("div",{class:"sec err"},CATALOG_ERR));
    const want=role==="DEVELOPER"?"需支持工具调用":"需支持 JSON 输出";
    const showAll=box._all;
    const hit=all.filter(m=>(!q || m.id.toLowerCase().includes(q) || m.name.toLowerCase().includes(q))
                           && (showAll || suits(m,role)));
    const free=hit.filter(m=>m.free), paid=hit.filter(m=>!m.free);
    const row=m=>el("div",{class:"pi"+(m.id===input.value?" cur":""),"data-val":m.id,onmousedown:e=>{e.preventDefault(); pick(m.id);}},
      el("div",{},el("span",{class:"id"},m.id), m.free?el("span",{class:"tag free"},"免费"):"",
        suits(m,role)?"":el("span",{class:"tag no"},want.replace("需","不")),),
      el("div",{class:"meta"},[m.name, "上下文 "+fmtCtx(m.context), fmtPrice(m)].filter(Boolean).join(" · ")));
    const toggle=el("a",{href:"#",onmousedown:e=>{e.preventDefault(); box._all=!showAll; show();}},
      showAll?"只看适合此角色的":"显示全部");
    box.append(el("div",{class:"sec"},`免费 ${free.length} 个（按能力从强到弱，${want}）  `,toggle));
    free.forEach(m=>box.append(row(m)));
    box.append(el("div",{class:"sec"},`付费 ${paid.length} 个（按价格从高到低）`));
    paid.forEach(m=>box.append(row(m)));
    if(!hit.length) box.append(el("div",{class:"pi meta"},"没有匹配的模型；可以直接输入 ID"));
    positionPicker(box, input);
  };
  input.addEventListener("focus", ()=>show(false));   // opening shows the whole list
  input.addEventListener("click", ()=>{ if(!openPicker || openPicker._input!==input) show(false); });
  input.addEventListener("input", ()=>show(true));     // typing filters it
  input.addEventListener("keydown", e=>{
    if(e.key==="Escape"){ closePicker(); return; }
    if(e.key==="ArrowDown"){ e.preventDefault(); if(!openPicker||openPicker._input!==input) show(false); else moveActive(1); return; }
    if(e.key==="ArrowUp"){ e.preventDefault(); if(openPicker&&openPicker._input===input) moveActive(-1); return; }
    if(e.key==="Enter" && openPicker && openPicker._input===input){
      const cur=openPicker.querySelector(".pi.active[data-val]");
      if(cur){ e.preventDefault(); input.value=cur.dataset.val; set(cur.dataset.val); closePicker(); }
    }
  });
}

// Same role icons as the run page and the board (v10.44, Fable 2-8).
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
  // CSS attr() rendering keeps the letter out of the title's textContent.
  if(letter){ const b=document.createElement("span"); b.className="role-letter"; b.dataset.letter=letter; b.setAttribute("aria-hidden","true"); s.append(b); }
  return s;
}
// Instance letter for badges: developer-a -> "A", developer-b -> "B".
function devLetter(id){
  const m = /^developer-([a-z])$/i.exec(id || "");
  return m ? m[1].toUpperCase() : null;
}
// Agent roles are uppercase ("DEVELOPER"); worker ids carry a suffix
// ("developer-a") — both fold to the base role.
function roleBase(role){
  const r=(role||"").toLowerCase();
  return r.startsWith("developer") ? "developer" : r;
}

function renderAgents(){
  const box=document.getElementById("agents"); box.innerHTML="";
  for (const [id,a] of Object.entries(cfg.agents||{})) {
    const out=el("div",{class:"result"});
    // The provider dropdown only picks which list the picker shows (and the
    // concurrency cap). For direct agents the call itself follows the model
    // id's prefix (config.provider_of_model); for CLI executors the CLI
    // resolves the model from its own config. When prefix and dropdown
    // disagree on a direct agent the call silently uses the prefix's
    // provider, so say so on the card (v10.20).
    const provWarn=el("div",{class:"hint warn ctrl-note",role:"status"});
    const syncProvWarn=()=>{
      // The call follows the model id's prefix, not the dropdown — for
      // every executor: LiteLLM resolves the prefix from the app's list,
      // the CLIs resolve it from their own config. A prefix the app knows
      // (its own providers, OpenCode's built-in `opencode`, omp's probed
      // providers) that disagrees with the dropdown is worth flagging;
      // a wholly unknown prefix fails elsewhere (config check / test).
      const prefix=(a.model||"").split("/")[0];
      const known=!!prefix && (!!(cfg.providers||{})[prefix] || prefix==="opencode" || OMP_PROVIDERS.includes(prefix));
      const mismatch=known && prefix!==a.provider;
      provWarn.style.display=mismatch?"":"none";
      if(mismatch) provWarn.textContent=
        `⚠ 主模型前缀是 ${prefix}/：调用按前缀走 ${prefix}，厂商下拉只影响模型列表与并发上限。`;
    };
    // The current provider is always kept as an option, so switching
    // executors never silently rewrites the config: the dropdown shows
    // the stored value until the user picks another one.
    const provOpts=[...new Set([...providersForExecutor(a.executor||"llm"), a.provider].filter(Boolean))];
    const prov=el("select",{onchange:e=>{a.provider=e.target.value; changed(); syncProvWarn(); syncProvSrc();}},
      provOpts.map(p=>{const o=el("option",{value:p},providerOptionLabel(p)); if(p===a.provider) o.selected=true; return o;}));
    // One line under the provider row says where this provider's models
    // come from, but only when the answer is not the app's own list.
    const provSrc=el("div",{class:"hint ctrl-note",role:"status"});
    const syncProvSrc=()=>{
      const exec=a.executor||"llm";
      let text="";
      if(exec==="opencode" && a.provider==="opencode")
        text="模型来自 OpenCode 内置免费模型（实时列表），无需 Key，调用走 OpenCode CLI。";
      else if(exec==="omp" && a.provider && !(cfg.providers||{})[a.provider])
        text="模型来自 omp 自身的厂商配置，原样传入 omp CLI。";
      provSrc.style.display=text?"":"none";
      provSrc.textContent=text;
    };
    const model=el("input",{class:"model",value:a.model,autocomplete:"off",placeholder:"点击选择或直接输入",
      title:a.model||"",
      oninput:e=>{a.model=e.target.value.trim(); e.target.title=a.model; changed(); syncProvWarn();},
      onfocus:e=>{ e.target.value=a.model; },
      onblur:e=>{ applyModelDisplay(e.target, a.model); }});
    attachPicker(model, ()=>a.role, ()=>a.provider,
      v=>{a.model=v; model.title=v; changed(); syncProvWarn();},
      p=>{a.provider=p; changed(); renderAgents();},
      ()=>a.executor||"llm");
    const reas=el("select",{onchange:e=>{a.reasoning=e.target.value; changed();}},
      ["low","medium","high"].map(r=>{const o=el("option",{value:r},r); if(r===(a.reasoning||"medium")) o.selected=true; return o;}));
    const fb=el("textarea",{placeholder:a.role==="REVIEWER"?"建议留空：Reviewer 不静默降级":"每行一个，按顺序尝试",
      oninput:e=>{a.fallbacks=e.target.value.split("\n").map(s=>s.trim()).filter(Boolean); changed();}});
    fb.value=(a.fallbacks||[]).join("\n");
    // v10.50 U-3: the box grows with its content (2 lines to 5, CSS
    // max-height) — the old fixed-height empty box ate half a card.
    const growFb=()=>{ fb.style.height="auto"; fb.style.height=Math.min(fb.scrollHeight+2,132)+"px"; };
    fb.addEventListener("input",growFb);
    setTimeout(growFb,0);
    // An empty fallback box used to eat half of every agent card: it stays
    // folded behind an add button until it has content (or is opened once).
    const fbRow=(a.fallbacks||[]).length || fbOpen.has(id)
      ? el("div",{class:"row"},el("label",{},"备用模型"),fb)
      : el("div",{class:"row"},el("label",{},"备用模型"),
          el("button",{class:"btn-sm quiet",onclick:()=>{ fbOpen.add(id); renderAgents();
            setTimeout(()=>document.querySelector("#ag-card-"+CSS.escape(id)+" textarea")?.focus(),0); }},"＋ 添加备用模型"));
    let execRow=null;
    if(a.role==="DEVELOPER"){
      const names=executorOptions();
      const sel=el("select",{onchange:e=>{a.executor=e.target.value; changed(); renderAgents();}},
        names.map(n=>{const t=((EXECS||[]).find(e=>e.name===n)||{}).title;
          const o=el("option",{value:n},n==="llm"?"内置（LiteLLM 直连）":(t||n)); if(n===(a.executor||"llm")) o.selected=true; return o;}));
      execRow=el("div",{class:"row"},el("label",{},"执行器"),sel);
    }
    const cnRole=((AIDT.words.role||{})[a.role.toLowerCase()]||"").split(" ")[0];
    // The subtitle drops the leading role name ("经理 · 拆需求…" →
    // "拆需求…"): the role is already the card title, repeating it in the
    // subtitle reads as a stutter (Opus ②-5). A hint without " · " is
    // left untouched.
    const roleDesc=(ROLE_CN[a.role]||"").replace(/^[^·]+·\s*/,"");
    // The name input is the first form row and the role badge is gone —
    // the title keeps the mono id (2-6). The title also carries the
    // coloured role icon (v10.44, Fable 2-8), same set as the run page.
    const namein=el("input",{class:"namein",value:a.name||"",placeholder:"显示名（可选）",
      oninput:e=>{a.name=e.target.value; changed();}});
    const delBtn = a.role==="DEVELOPER"
      ? el("button",{class:"btn-sm icon-del",title:"删除 "+id,onclick:()=>removeDeveloper(id)}) : null;
    if(delBtn) delBtn.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg>';
    // The executor note sits on its own line under the executor row,
    // aligned to the control column like the provider warning (3-2).
    const execNoteRow = a.role==="DEVELOPER"
      ? el("div",{class:"hint ctrl-note"}, executorBlurb(a.executor)) : null;
    box.append(el("div",{class:"card",id:"ag-card-"+id},
      el("div",{class:"title"},roleIcon(roleBase(a.role), a.role==="DEVELOPER" ? devLetter(id) : null),el("b",{title:a.name || cnRole || id},a.name || cnRole || id),
        (a.name || cnRole) && (a.name || cnRole) !== id ? el("span",{class:"hint mono",title:id},id) : "",
        ...(delBtn ? [el("span",{style:"flex:1"}), delBtn] : [])),
      el("div",{class:"hint"},roleDesc),
      el("div",{class:"row"},el("label",{},"显示名"),namein),
      // v10.20: provider and reasoning each get their own row — sharing
      // one flex-wrap row left the reasoning label stranded at the end
      // of the line with its select dropped below on narrow cards.
      el("div",{class:"row"},el("label",{},"厂商"),prov),
      provSrc,
      el("div",{class:"row"},el("label",{},"推理强度"),reas),
      ...(execRow?[execRow]:[]),
      ...(execNoteRow?[execNoteRow]:[]),
      // v10.20: the model input takes a whole row; test / recommend sit
      // on the next row, both plain buttons at one height.
      el("div",{class:"row"},el("label",{},"主模型（优先）"),model),
      // Warnings and results sit directly under the main-model input,
      // aligned to the control column (3-1). The result div keeps its
      // own class (testModel/applyRecommended restyle it per call), so
      // the alignment wrapper sits outside it.
      provWarn,
      el("div",{class:"ctrl-note"},out),
      el("div",{class:"row ctrl-note"},
        el("button",{class:"btn-sm",onclick:()=>testModel(a.model,a.reasoning,out,a.executor)},"测试"),
        el("button",{class:"btn-sm",title:"从当前厂商里挑一个能力最强的模型",onclick:()=>applyRecommended(a,out)},"推荐模型")),
      fbRow,
      // Plain secondary (UI review cross-page #4), reversing v10.50 U-2:
      // five accent-filled buttons on one page meant no primary at all.
      // 测试/推荐模型 are the same weight; this row just runs them in
      // sequence, so it reads as part of the same button group.
      el("div",{class:"row ctrl-note"},el("button",{class:"btn-sm",onclick:async()=>{for(const m of [a.model,...(a.fallbacks||[])]) await testModel(m,a.reasoning,out,a.executor);}}, "依次测试全部"))
    ));
    syncProvWarn(); syncProvSrc();
  }
  box.append(el("button",{class:"adddev",onclick:addDeveloper},"＋ 添加 Developer"));
  // Long ids show middle-ellipsised until focused (see applyModelDisplay).
  box.querySelectorAll("input.model").forEach(inp=>applyModelDisplay(inp, inp.title));
}

let EXECS=null, OMP_PROVIDERS=[];
// ---- the provider dropdown follows the executor (v10.30) ----
// The model universe belongs to the executor, not to the app's provider
// list: direct calls use the app's providers; OpenCode resolves its own
// providers plus its built-in `opencode` free models; omp resolves its own
// providers from ~/.omp/agent/models.yml. The dropdown offers exactly the
// universe the executor can call.
function providersForExecutor(exec){
  const base=Object.keys(cfg.providers||{});
  if(exec==="opencode") return [...new Set([...base, "opencode"])];
  if(exec==="omp") return [...new Set([...base, ...OMP_PROVIDERS])];
  return base;
}
function providerOptionLabel(p){ return p==="opencode" ? "opencode（内置免费）" : p; }
function executorOptions(){
  const names=(EXECS||[]).filter(e=>!e.internal && !e.planned).map(e=>e.name);
  const out=[...new Set([...(names.length?names:["opencode"]), "llm"])];
  return out;
}
function addDeveloper(){
  cfg.agents=cfg.agents||{};
  const devs=Object.entries(cfg.agents).filter(([,a])=>a.role==="DEVELOPER");
  let id="";
  for (const ch of "abcdefghijklmnopqrstuvwxyz") { const cand="developer-"+ch; if(!cfg.agents[cand]){ id=cand; break; } }
  if(!id) id="developer-"+Date.now().toString(36);
  const base=devs.length? structuredClone(devs[devs.length-1][1])
    : {provider:Object.keys(cfg.providers||{})[0]||"", model:"", reasoning:"medium", fallbacks:[], executor:"opencode"};
  cfg.agents[id]={...base, id, role:"DEVELOPER", name:""};
  changed(); renderAll();
  setTimeout(()=>document.getElementById("ag-card-"+id)?.scrollIntoView({behavior:"smooth",block:"center"}),50);
  toast("已添加 "+id+"，选好厂商和模型后会自动保存");
}
async function removeDeveloper(id){
  try {
    const f=await api("/api/flow");
    const active=(f.roles&&f.roles.developer&&f.roles.developer.active)||[];
    if(active.some(x=>x.id===id)){ toast("✕ "+id+" 正在执行任务，不能删除"); return; }
  } catch(e){ /* flow unavailable: fall through to the confirm below */ }
  if(!confirm("删除 Developer "+id+"？保存后将从配置中移除。")) return;
  delete cfg.agents[id]; changed(); renderAll(); toast("已删除 "+id);
}

function renderRouting(){
  const box=document.getElementById("routing"); box.innerHTML="";
  cfg.developer_routing = cfg.developer_routing || {};
  for (const k of ["simple","complex"]) {
    const out=el("div",{class:"result"});
    const inp=el("input",{class:"model",value:cfg.developer_routing[k]||"",autocomplete:"off",
      oninput:e=>{cfg.developer_routing[k]=e.target.value.trim(); changed();}});
    // A routing override has no single executor (any Developer may run the
    // task), so the list source is inferred from the provider name itself:
    // `opencode` is the OpenCode CLI's own provider, an omp provider is
    // omp's, anything else reads the /models endpoint.
    const routingExec=()=>{ const p=(cfg.developer_routing[k]||"openrouter/").split("/")[0];
      return p==="opencode" ? "opencode" : OMP_PROVIDERS.includes(p) ? "omp" : "llm"; };
    attachPicker(inp, ()=>"DEVELOPER", ()=>(cfg.developer_routing[k]||"openrouter/").split("/")[0], v=>{cfg.developer_routing[k]=v; changed();},
      undefined, routingExec);
    box.append(el("div",{class:"row"},el("label",{},k==="simple"?"简单任务":"复杂任务"),inp,
      el("button",{class:"btn-sm",onclick:()=>testModel(cfg.developer_routing[k],"medium",out,routingExec())},"测试"),out));
  }
  box.append(el("div",{class:"hint"},"任务被规划为 simple / complex 时，这里配置的模型会覆盖 Developer 主模型；留空则使用主模型。看板会显示实际使用的模型。"));
}

let EXECFG=null;
async function loadExecInfra(){
  try { const r=await api("/api/executors"); EXECS=r.executors||[]; } catch(e){ EXECS=EXECS||[]; }
  try { EXECFG=await api("/api/opencode-config"); } catch(e){ EXECFG=null; }
  // omp's providers are probed at runtime and can be slow (a CLI probe plus
  // a config-file read): fetch them without blocking the page, and re-render
  // the agent cards when they arrive.
  api("/api/executor-providers?executor=omp")
    .then(r=>{ OMP_PROVIDERS=r.providers||[]; renderAgents(); }).catch(()=>{});
  renderExecutors(); renderAgents();
  if(S) renderChecks(S.errors || [], S.warnings || []);  // checks can now offer the opencode.json one-click fix
}
function renderExecutors(){
  const box=document.getElementById("opencode"); if(!box) return; box.innerHTML="";
  cfg.opencode = cfg.opencode || {auto_approve:true, model_map:{}};
  const oc=cfg.opencode; oc.model_map = oc.model_map || {};
  const list=EXECS||[];
  const ocEntry=list.find(e=>e.name==="opencode");
  const block=el("div",{class:"exec-block"});
  block.append(el("div",{class:"exec-head"},el("b",{},"OpenCode"),
    ocEntry ? el("span",{class:ocEntry.available?"ok":"err"},ocEntry.available?"已安装":"✕ 未安装")
            : el("span",{class:"hint"},"检测中…"),
    ocEntry&&ocEntry.detail ? el("span",{class:"hint"},ocEntry.detail) : ""));
  const cb=el("input",{type:"checkbox",onchange:e=>{oc.auto_approve=e.target.checked; changed();}});
  cb.checked = oc.auto_approve !== false;
  const ta=el("textarea",{placeholder:"deepseek/deepseek-flash = deepseek/deepseek-v4-flash",
    oninput:e=>{ const m={}; e.target.value.split("\n").forEach(l=>{ const [a,b]=l.split("=").map(x=>x&&x.trim());
      if(a&&b) m[a]=b; }); oc.model_map=m; changed(); }});
  ta.value = Object.entries(oc.model_map).map(([a,b])=>`${a} = ${b}`).join("\n");
  block.append(el("div",{class:"row"},cb,el("span",{},"自动批准工具权限（--auto，只在一次性 worktree 里运行）")),
    el("div",{class:"row"},el("label",{},"模型名映射"),ta),
    el("div",{class:"hint"},"OpenCode 的模型名和上面不一样时才需要填，每行「上面的模型 = OpenCode 的模型」。用 ai-dev-team opencode-check 检查。"));
  if(EXECFG){
    if(!EXECFG.needed.length)
      block.append(el("div",{class:"hint"},"当前没有 Developer 通过 OpenCode 使用带自定义地址的厂商，无需配置 opencode.json。"));
    for (const row of EXECFG.needed) {
      if(row.present){
        block.append(el("div",{class:"row"},el("span",{class:"ok"},`✓ opencode.json 已包含 ${row.provider}（${row.api_base}）`)));
      } else {
        const snippet=JSON.stringify({provider:{[row.provider]:{npm:"@ai-sdk/openai-compatible",
          options:{baseURL:row.api_base, apiKey:"{env:"+row.api_key_env+"}"}}}},null,2);
        block.append(el("div",{class:"row"},
          el("span",{class:"warn"},`! opencode.json 还没有 ${row.provider} 的条目（${row.api_base}），Developer 经 OpenCode 调用它会失败`),
          el("button",{class:"btn-sm",onclick:async()=>{ try{ await navigator.clipboard.writeText(snippet); toast("已复制配置片段，粘贴到 ~/.config/opencode/opencode.json"); }catch(e){ toast("复制失败："+e.message); } }},"复制配置片段"),
          el("button",{class:"btn-sm",onclick:async()=>{ try{ EXECFG=await api("/api/opencode-config",{config:cfg, provider:row.provider}); toast("✓ 已写入 opencode.json"); renderExecutors(); validateSoon(); }catch(e){ toast("✕ "+e.message); } }},"一键写入")));
      }
    }
  }
  box.append(block);
  for (const e of list.filter(x=>!x.internal && x.name!=="opencode")) {
    if(e.planned){
      box.append(el("div",{class:"exec-block"},
        el("div",{class:"exec-head"},el("b",{},e.title),el("span",{class:"badge"},"待接入")),
        el("div",{class:"hint"},(e.detail?e.detail+"。":"")+"执行器适配器将在后续版本接入，现在还不能选用。")));
      continue;
    }
    const blk=el("div",{class:"exec-block"});
    blk.append(el("div",{class:"exec-head"},el("b",{},e.title),
      el("span",{class:e.available?"ok":"err"},e.available?"已安装":"✕ 未安装"),
      e.detail ? el("span",{class:"hint"},e.detail) : ""));
    if(e.name==="omp"){
      cfg.omp = cfg.omp || {model_map:{}}; cfg.omp.model_map = cfg.omp.model_map || {};
      const om=cfg.omp;
      const ta=el("textarea",{placeholder:"agnes/agnes-3.0-flash = coarena/deepseek-v4-flash",
        oninput:e=>{ const m={}; e.target.value.split("\n").forEach(l=>{ const [a,b]=l.split("=").map(x=>x&&x.trim());
          if(a&&b) m[a]=b; }); om.model_map=m; changed(); }});
      ta.value = Object.entries(om.model_map).map(([a,b])=>`${a} = ${b}`).join("\n");
      blk.append(el("div",{class:"row"},el("label",{},"模型名映射"),ta),
        el("div",{class:"hint"},"omp 用它自己的模型名（读 ~/.omp/agent/models.yml）时才需要填，每行「上面的模型 = omp 的模型」；留空则原样传入。"));
    }
    box.append(blk);
  }
}

function providerGroups(){
  // Providers sharing one service (same api_base + key env) render as one main
  // row plus namespace sub-rows: e.g. 9router and 9router-bailian.
  const groups=new Map();
  for (const [name,p] of Object.entries(cfg.providers||{})) {
    if(!p.api_base || !p.api_key_env) continue;
    const key=p.api_base+"|"+p.api_key_env;
    if(!groups.has(key)) groups.set(key,[]);
    groups.get(key).push(name);
  }
  const out=new Map();
  for (const names of groups.values())
    if(names.length>1) names.forEach((n,i)=>out.set(n,{main:names[0], first:i===0, members:names}));
  return out;
}
const openProviders=new Set();
function renderProviders(){
  const tb=document.getElementById("providers"); tb.innerHTML="";
  const groups=providerGroups();
  const field=(label,input)=>el("div",{class:"prov-field"},el("label",{},label),input);
  const concIn=p=>el("input",{type:"number",min:"1",value:p.max_concurrency??"",placeholder:"不限",
    oninput:e=>{const v=e.target.value.trim(); if(v==="") delete p.max_concurrency; else p.max_concurrency=Number(v); changed();}});
  const prefixIn=p=>el("input",{value:p.model_prefix||"",placeholder:"留空无前缀，例如 cbai/",
    oninput:e=>{const v=e.target.value.trim(); if(v) p.model_prefix=v; else delete p.model_prefix; changed();}});
  const testBtn=name=>{
    const res=el("span",{class:"testres"});
    const btn=el("button",{class:"btn-sm",onclick:async()=>{
      res.className="testres hint"; res.textContent="测试中…";
      try{
        const r=await api("/api/router-status?provider="+encodeURIComponent(name));
        const map={ok:["ok","已连接"+(r.models!=null?` · ${r.models} 个模型`:"")],
                   unreachable:["err","未连接（服务未启动或地址不对）"],
                   auth:["err","Key 被拒绝（401/403）"], no_key:["warn","还没有设置 Key"],
                   error:["err","检测失败"], unknown_provider:["err","厂商不存在"]};
        const [cls,text]= r.transient ? ["warn","连接不稳定（单次探测失败，未确认）"]
                                      : (map[r.status]||["err","检测失败"]);
        res.className="testres "+cls; res.textContent=text;
      }catch(e){ res.className="testres err"; res.textContent="检测失败："+e.message; }
    }},"测试连接");
    return el("span",{class:"btn-group"},btn,res);
  };
  for (const [name,p] of Object.entries(cfg.providers||{})) {
    const grp=groups.get(name);
    const k=S.keys[name]||{};
    const open=openProviders.has(name);
    const chev=el("span",{class:"chev"});
    chev.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m9 6 6 6-6 6"/></svg>';
    const editRow=el("tr",{class:"prov-edit","data-name":name});
    if(!open) editRow.style.display="none";
    const toggle=()=>{ const now=editRow.style.display==="none";
      editRow.style.display=now?"":"none"; row.classList.toggle("open",now);
      if(now) openProviders.add(name); else openProviders.delete(name); };
    let row;
    if(grp && !grp.first){
      row=el("tr",{class:"prov-row prov-sub"+(open?" open":""),"data-name":name},
        el("td",{},chev,"↳ ",el("b",{},name),p.model_prefix?el("span",{class:"hint"}," 前缀 "+p.model_prefix):""),
        el("td",{},"与 "+grp.main+" 共用 Key"),
        el("td",{class:"hint"},"同左"),
        el("td",{},testBtn(name)));
      editRow.append(el("td",{colspan:"4"},el("div",{class:"prov-fields"},
        field("并发上限",concIn(p)),
        field("模型前缀",prefixIn(p)),
        field("操作",el("span",{},el("button",{class:"btn-sm danger",onclick:()=>removeProvider(name,p,k)},"删除厂商"))))));
    } else {
      const sibs=grp? grp.members.filter(n=>n!==name) : [];
      const syncSibs=(fld,value)=>{ for (const s of sibs){ const q=cfg.providers[s]; if(value) q[fld]=value; else delete q[fld]; } };
      const has=k.source==="env"||k.source==="file";
      const status = k.source==="env" ? el("span",{class:"ok"},"已保存（环境变量）")
                   : k.source==="file" ? el("span",{class:"ok"},"已保存") : el("span",{class:"warn"},"✕ 未设置");
      const keyIn=el("input",{type:"password",placeholder:"粘贴 Key",autocomplete:"off"});
      const saveKey=async()=>{ if(!keyIn.value){ keyIn.focus(); toast("先粘贴 Key"); return; }
        try{ S=await api("/api/key",{name:p.api_key_env,value:keyIn.value,config:cfg}); toast("✓ "+name+" 的 Key 已保存");
          renderProviders(); renderRouterCards(); validateSoon(); }
        catch(e){ toast("✕ "+e.message); } };
      keyIn.addEventListener("keydown",e=>{ if(e.key==="Enter") saveKey(); });
      const keyEditor=el("span",{class:"keyedit btn-group"},keyIn,el("button",{class:"btn-sm",onclick:saveKey},"保存 Key"));
      const keyActs=el("div",{class:"btn-group"});
      if(has){
        keyEditor.style.display="none";
        const replace=el("button",{class:"btn-sm",onclick:()=>{ replace.style.display="none"; keyEditor.style.display=""; keyIn.focus(); }},"更换 Key");
        keyActs.append(replace, keyEditor);
        if(k.source==="file") keyActs.append(el("button",{class:"btn-sm",onclick:async()=>{
          if(!confirm("删除 "+name+" 的 Key？")) return;
          S=await api("/api/key",{name:p.api_key_env,delete:true,config:cfg}); toast(name+" 的 Key 已删除"); renderProviders(); renderRouterCards(); validateSoon(); }},"删除 Key"));
      } else keyActs.append(keyEditor);
      row=el("tr",{class:"prov-row"+(open?" open":""),"data-name":name},
        el("td",{},chev,el("b",{},name),...(sibs.length?[el("div",{class:"hint"},"同服务命名空间："+[name,...sibs].join("、"))]:[])),
        el("td",{class:"keystat"},status),
        el("td",{class:"mono prov-base"},p.api_base||el("span",{class:"hint"},"默认")),
        el("td",{},testBtn(name)));
      editRow.append(el("td",{colspan:"4"},el("div",{class:"prov-fields"},
        field("Key 变量名",el("input",{value:p.api_key_env||"",oninput:e=>{p.api_key_env=e.target.value.trim(); syncSibs("api_key_env",p.api_key_env); changed();}})),
        field("API Base",el("input",{value:p.api_base||"",placeholder:"留空用默认",
          oninput:e=>{const v=e.target.value.trim(); if(v) p.api_base=v; else delete p.api_base; syncSibs("api_base",v||undefined); changed();}})),
        field("并发上限",concIn(p)),
        field("模型前缀",prefixIn(p)),
        field("API Key",keyActs),
        field("操作",el("span",{},el("button",{class:"btn-sm danger",onclick:()=>removeProvider(name,p,k)},"删除厂商"))))));
    }
    row.addEventListener("click",e=>{ if(!e.target.closest("button")) toggle(); });
    tb.append(row, editRow);
  }
}

function providerUsers(name){
  const out=[];
  for (const [id,a] of Object.entries(cfg.agents||{}))
    if(a.provider===name || String(a.model||"").startsWith(name+"/") || (a.fallbacks||[]).some(f=>f.startsWith(name+"/"))) out.push(id);
  for (const [k,m] of Object.entries(cfg.developer_routing||{})) if(String(m||"").startsWith(name+"/")) out.push("复杂度路由 "+k);
  return out;
}
async function removeProvider(name,p,k){
  const users=providerUsers(name);
  if(users.length){ toast("✕ 还在用 "+name+"："+users.join("、")+"。先把它们换成别的厂商"); return; }
  const withKey=k.source==="file";
  if(!confirm("删除厂商 "+name+(withKey?"（连同已保存的 Key）":"")+"？")) return;
  try{
    if(withKey) S=await api("/api/key",{name:p.api_key_env,delete:true,config:cfg});
    delete cfg.providers[name]; changed(); renderAll(); toast("已删除 "+name);
  }catch(e){ toast("✕ "+e.message); }
}

function renderDefaults(){
  const box=document.getElementById("defaults"); box.innerHTML=""; cfg.defaults=cfg.defaults||{};
  const F=[["timeout_s","单次模型调用超时（秒）"],["max_retries","最多返工次数（≤3）"],
           ["max_concurrency","并发 Developer 数"],["lease_seconds","任务租约（秒）"]];
  // Two-column grid (v10.44, Fable 3-4): one row per parameter used to
  // stretch four label+input pairs across the whole card width.
  const grid=el("div",{class:"defaults-grid"});
  for (const [k,lab] of F) grid.append(el("div",{class:"def-item"},el("label",{},lab),
    el("input",{type:"number",value:cfg.defaults[k]??"",style:"width:90px",
      oninput:e=>{cfg.defaults[k]=e.target.value===""?undefined:Number(e.target.value); changed();}})));
  box.append(grid);
}

function renderPrices(){
  const box=document.getElementById("prices"); if(!box) return; box.innerHTML="";
  cfg.prices = cfg.prices || {};
  if(!Object.keys(cfg.prices).length){
    box.append(el("div",{class:"hint"},"未自定义价格：所有模型都按内置价格表估算。在这里添加一行即可覆盖某个模型的单价。"));
    box.append(el("div",{class:"row"},
      el("button",{class:"btn-sm quiet",onclick:()=>{ cfg.prices["新模型"]={input:0,output:0}; changed(); renderPrices(); }},"+ 添加一行")));
    return;
  }
  const table=el("table",{},
    el("thead",{},el("tr",{},el("th",{},"模型名包含"),el("th",{},"输入 $/1M"),el("th",{},"输出 $/1M"),el("th",{}))));
  const tb=el("tbody",{});
  for(const [key, val] of Object.entries(cfg.prices)){
    const kin=el("input",{value:key,style:"width:220px",onchange:e=>{
      const nk=e.target.value.trim();
      if(nk && nk!==key){ cfg.prices[nk]=cfg.prices[key]; delete cfg.prices[key]; changed(); renderPrices(); }
      else if(!nk){ delete cfg.prices[key]; changed(); renderPrices(); } }});
    const iin=el("input",{value:val.input??"",type:"number",step:"0.01",min:"0",style:"width:110px",
      onchange:e=>{ cfg.prices[key].input=parseFloat(e.target.value)||0; changed(); }});
    const iout=el("input",{value:val.output??"",type:"number",step:"0.01",min:"0",style:"width:110px",
      onchange:e=>{ cfg.prices[key].output=parseFloat(e.target.value)||0; changed(); }});
    const del=el("button",{class:"btn-sm danger",onclick:()=>{ delete cfg.prices[key]; changed(); renderPrices(); }},"删除");
    tb.append(el("tr",{},el("td",{},kin),el("td",{},iin),el("td",{},iout),el("td",{},del)));
  }
  table.append(tb); box.append(table);
  box.append(el("div",{class:"row"},
    el("button",{class:"btn-sm quiet",onclick:()=>{ cfg.prices["新模型"]={input:0,output:0}; changed(); renderPrices(); }},"+ 添加一行")));
}
function renderAll(){
  renderAgents(); renderRouting(); renderExecutors(); renderProviders(); renderDefaults(); refreshDatalist();
  renderChecks(S.errors,S.warnings); renderRouterCards(); renderPrices(); }

async function loadAbout(){
  const box=document.getElementById("aboutCard"); if(!box) return;
  try {
    const a=await api("/api/about");
    box.innerHTML="";
    const lines=[["版本","AI Dev Team "+a.version],["配置文件",a.config_path],
      ["数据库",a.db_path],["数据目录",a.data_dir]];
    // The version is a name, not a path: it reads in body type, while the
    // three paths stay mono (v10.44, Fable 3-8).
    for(const [i,[k,v]] of lines.entries())
      box.append(el("div",{class:"row"},el("label",{},k),el("span",i===0?{}:{class:"mono"},v)));
    box.append(el("div",{class:"row"},
      el("button",{class:"btn-sm",onclick:async()=>{
        const text=["AI Dev Team "+a.version,"config: "+a.config_path,"db: "+a.db_path,
          "data: "+a.data_dir,"ua: "+navigator.userAgent,
          "problems: "+(S.errors||[]).join("; ")||"problems: none"].join("\n");
        try { await navigator.clipboard.writeText(text); toast("诊断信息已复制"); }
        catch(e){ toast("复制失败"); } }},"复制诊断信息"),
      el("span",{class:"hint"},"报问题时把诊断信息一并发来，定位最快。")));
  } catch(e){ box.innerHTML=""; box.append(el("div",{class:"hint"},"版本信息读取失败")); }
}
async function load(){ S=await api("/api/state"); cfg=structuredClone(S.config); setDirty(false); renderAll(); refreshBackups(); loadExecInfra(); loadAbout(); }

// No JS prompt dialog: older pywebview builds on macOS ignore it, so the button did nothing.
const KNOWN_PROVIDERS={openrouter:{api_key_env:"OPENROUTER_API_KEY",api_base:"https://openrouter.ai/api/v1"},
  nvidia:{api_key_env:"NVIDIA_API_KEY",api_base:"https://integrate.api.nvidia.com/v1"},
  zhipuai:{api_key_env:"ZHIPU_API_KEY",api_base:"https://open.bigmodel.cn/api/paas/v4",litellm_provider:"openai"}};
function addProvider(){
  const inp=document.getElementById("newProvider"), name=inp.value.trim().toLowerCase();
  if(!name){ inp.focus(); toast("先输入厂商名"); return; }
  if(!/^[a-z0-9][a-z0-9_-]*$/.test(name)){ toast("✕ 厂商名只能用小写字母、数字、- 和 _"); return; }
  cfg.providers=cfg.providers||{};
  if(cfg.providers[name]){ toast(name+" 已经在列表里"); highlightProvider(name); return; }
  cfg.providers[name]=structuredClone(KNOWN_PROVIDERS[name]||{api_key_env:name.toUpperCase().replace(/[^A-Z0-9]/g,"_")+"_API_KEY"});
  inp.value=""; changed(); renderAll(); highlightProvider(name);
  toast("已添加 "+name+"，粘贴 Key 后点「保存 Key」");
}
function highlightProvider(name){
  const tr=[...document.querySelectorAll("#providers tr")].find(r=>r.dataset.name===name); if(!tr) return;
  tr.scrollIntoView({block:"center",behavior:"smooth"}); tr.classList.add("row-flash");
  setTimeout(()=>tr.classList.remove("row-flash"),2500);
}
document.getElementById("addProvider").onclick=addProvider;
document.getElementById("newProvider").addEventListener("keydown",e=>{ if(e.key==="Enter") addProvider(); });
document.getElementById("prune").onclick=async()=>{
  const days=Number(document.getElementById("keepDays").value||30);
  if(!confirm(`删除 ${days} 天前的历史数据？此操作不可撤销。`)) return;
  const out=document.getElementById("pruneHint");
  out.textContent="清理中…";
  try{
    const r=await api("/api/prune",{days});
    out.textContent=`已删除：事件 ${r.events} 条、用量 ${r.model_usage} 条、用量日志 ${r.calls} 条`+
      (r.attempts_pruned?`、到期 attempt 留痕 ${r.attempts_pruned} 个任务`:"")+"。";
    toast("历史数据已清理");
  }catch(e){ out.textContent="清理失败："+e.message; toast("✕ "+e.message); }
};
document.getElementById("previewDiff").onclick=async()=>{
  const wrap=document.getElementById("diffWrap");
  wrap.hidden=false; wrap.open=true;
  await refreshDiff();
};
document.getElementById("restoreBackup").onclick=async()=>{
  const name=document.getElementById("restoreBackup").dataset.name;
  if(!name || !confirm(`恢复备份 ${name}？当前配置会先备份后再替换。`)) return;
  try{
    const r=await api("/api/restore",{name});
    S={...r, config:r.config}; cfg=structuredClone(S.config); setDirty(false); renderAll();
    document.getElementById("diffWrap").hidden=true;
    refreshBackups();
    saveState("✓ 已恢复备份 "+name,"ok");
    toast("已恢复备份");
  }catch(e){ toast("✕ "+e.message); }
};
window.addEventListener("beforeunload",e=>{ if(dirty){ e.preventDefault(); e.returnValue=""; } });
load().catch(e=>document.body.innerHTML="<p style='padding:24px'>无法加载："+e.message+"<br>请用命令行打印的完整链接打开。<br><br><button onclick='location.reload()'>重新加载</button></p>");
if(IN_IFRAME){
  window.addEventListener("message",e=>{
    if(e.origin!==location.origin) return;
    if(e.data?.type==="aidt-change") loadLive();
    if(e.data?.type==="aidt-nav"){
      const t=document.querySelector(e.data.hash);
      if(t){ t.scrollIntoView({behavior:"smooth",block:"start"});
        const card=t.closest(".card")||t; card.classList.add("nav-flash");
        setTimeout(()=>card.classList.remove("nav-flash"),1700); }
    }
  });
}
document.addEventListener("visibilitychange",()=>{ if(isPageVisible()) loadLive(); });
loadLive(); setInterval(loadLive, IN_IFRAME ? 20000 : 5000);

// Settings section navigation: highlight the last section scrolled past.
(function(){
  const links=[...document.querySelectorAll("#sideNav a")];
  if(!links.length) return;
  const secs=links.map(a=>document.getElementById(a.getAttribute("href").slice(1))).filter(Boolean);
  if(!secs.length) return;
  // Embed mode has no sticky header, so sections sit higher in the frame.
  const THRESH = document.body.classList.contains("embed") ? 100 : 140;
  let ticking=false;
  const update=()=>{
    ticking=false;
    let cur=secs[0];
    for(const s of secs) if(s.getBoundingClientRect().top<=THRESH) cur=s;
    // At the very bottom the last sections can never reach the spy
    // threshold (the page runs out of scroll room): pin to the last one.
    if(window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2)
      cur=secs[secs.length-1];
    links.forEach(a=>a.classList.toggle("on", a.getAttribute("href")==="#"+cur.id));
  };
  document.addEventListener("scroll",()=>{ if(!ticking){ ticking=true; requestAnimationFrame(update); } },{passive:true});
  // Smooth-scroll on click instead of the browser's instant anchor jump;
  // replaceState keeps the hash shareable without a history entry.
  links.forEach(a=>a.addEventListener("click",e=>{
    const t=document.getElementById(a.getAttribute("href").slice(1));
    if(!t) return;
    e.preventDefault();
    t.scrollIntoView({behavior:"smooth",block:"start"});
    history.replaceState(null,"",a.getAttribute("href"));
  }));
  update();
})();
