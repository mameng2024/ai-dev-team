const TOKEN = new URLSearchParams(location.search).get("token");
if (new URLSearchParams(location.search).get("embed")) document.body.classList.add("embed");
document.getElementById("navBoard").href = "/dashboard?token=" + encodeURIComponent(TOKEN);
let S = null, cfg = null, dirty = false;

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
async function loadLive(){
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
function setDirty(v){ dirty=v; }
// Changes save themselves: once the config checks out, ~0.8 s after the last edit.
// The first save of a page visit backs up the old file; later ones don't, so backups don't pile up.
let backedUp=false, saving=false;
function saveState(text, cls){ const s=document.getElementById("saveState"); s.textContent=text; s.className=cls||"hint"; }
async function autoSave(){
  if(!dirty || saving) return; saving=true; saveState("保存中…");
  try{ const r=await api("/api/save",{config:cfg, backup:!backedUp}); backedUp=true;
    S={...r, config:r.config}; setDirty(false);
    saveState("✓ 已自动保存 "+new Date().toLocaleTimeString("zh-CN",{hour12:false}),"ok"); }
  catch(e){ saveState("✕ 保存失败："+e.message,"err"); }
  finally{ saving=false; if(dirty) validateSoon(); } }
function changed(){ setDirty(true); refreshDatalist(); validateSoon(); }

let vt=null;
function validateSoon(){ clearTimeout(vt); vt=setTimeout(async()=>{
  try { const r=await api("/api/validate",{config:cfg}); renderChecks(r.errors,r.warnings);
    if(r.errors.length){ if(dirty) saveState("✕ 有错误，修改还没保存","err"); }
    else await autoSave(); }
  catch(e){ renderChecks([e.message],[]); } },800); }
function renderChecks(errors, warnings){
  const ul=document.getElementById("checks"); ul.innerHTML="";
  errors.forEach(e=>ul.append(el("li",{class:"err"},"✕ "+e)));
  warnings.forEach(w=>ul.append(el("li",{class:"warn"},"! "+w)));
  if(!errors.length && !warnings.length) ul.append(el("li",{class:"ok"},"✓ 配置有效"));
}

async function testModel(model, reasoning, out){
  out.className="result"; out.textContent="测试中… "+model;
  try { const r=await api("/api/test",{config:cfg, model, reasoning});
    if(r.ok){ out.className="result ok"; out.textContent=`✓ ${model}  ${r.latency_ms} ms  in ${r.input_tokens} / out ${r.output_tokens} tokens`; }
    else { out.className="result err";
      const CAUSE=AIDT.words.testCause;
      out.textContent=`✕ ${model} · ${CAUSE[r.cause]||"调用失败"}`
        + (r.hint?`\n${r.hint}`:"") + `\n${r.error}`; } }
  catch(e){ out.className="result err"; out.textContent="✕ "+e.message; }
}

// One click: the strongest free OpenRouter model that suits this role's output needs.
async function applyRecommended(a, out){
  const role=(a.role||"").toUpperCase();
  if(!isOpenRouter((a.model||"").split("/")[0]||a.provider)){
    toast("推荐模型来自 OpenRouter；当前厂商没有在线列表，请直接输入 ID"); return;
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
  return (m.free ? (m.twin?"付费版 ":"") : "") + f(m.price_in)+" / "+f(m.price_out)+" 每百万 tokens"; }
let openPicker=null;
function closePicker(){ if(openPicker){ openPicker.remove(); openPicker=null; } }
document.addEventListener("mousedown", e=>{ if(openPicker && !openPicker.contains(e.target) && !openPicker._input.contains(e.target)) closePicker(); });
window.addEventListener("resize", closePicker);
function attachPicker(input, roleFn, provFn, set){
  const show=async(typed)=>{
    const role=roleFn(), prov=provFn();
    if(!openPicker || openPicker._input!==input){ closePicker();
      const box=el("div",{class:"picker"}); box._input=input; document.body.append(box); openPicker=box; }
    const box=openPicker, r=input.getBoundingClientRect();
    box.style.left=(r.left+window.scrollX)+"px"; box.style.top=(r.bottom+window.scrollY+4)+"px";
    box.style.width=Math.max(r.width,420)+"px";
    if(typed===true) box._q=input.value.trim().toLowerCase(); else if(typed===false) box._q="";
    const q=box._q||"";
    const pick=v=>{ input.value=v; set(v); closePicker(); };
    box.innerHTML="";
    if(!isOpenRouter(prov)){
      box.append(el("div",{class:"sec"},"该厂商没有在线模型列表，可直接输入 ID；下面是配置里 "+prov+" 已用过的"));
      const mine=allModels().filter(m=>m.startsWith(prov+"/"));
      (mine.length?mine:allModels()).forEach(m=>box.append(el("div",{class:"pi",onmousedown:e=>{e.preventDefault(); pick(m);}},el("span",{class:"id"},m))));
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
    const row=m=>el("div",{class:"pi"+(m.id===input.value?" cur":""),onmousedown:e=>{e.preventDefault(); pick(m.id);}},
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
  };
  input.addEventListener("focus", ()=>show(false));   // opening shows the whole list
  input.addEventListener("click", ()=>{ if(!openPicker || openPicker._input!==input) show(false); });
  input.addEventListener("input", ()=>show(true));     // typing filters it
  input.addEventListener("keydown", e=>{ if(e.key==="Escape") closePicker(); });
}

function renderAgents(){
  const box=document.getElementById("agents"); box.innerHTML="";
  const providers=Object.keys(cfg.providers||{});
  for (const [id,a] of Object.entries(cfg.agents||{})) {
    const out=el("div",{class:"result"});
    const prov=el("select",{onchange:e=>{a.provider=e.target.value; changed();}},
      providers.map(p=>{const o=el("option",{value:p},p); if(p===a.provider) o.selected=true; return o;}));
    const model=el("input",{class:"model",value:a.model,autocomplete:"off",placeholder:"点击选择或直接输入",
      oninput:e=>{a.model=e.target.value.trim(); changed();}});
    attachPicker(model, ()=>a.role, ()=>a.provider, v=>{a.model=v; changed();});
    const reas=el("select",{onchange:e=>{a.reasoning=e.target.value; changed();}},
      ["low","medium","high"].map(r=>{const o=el("option",{value:r},r); if(r===(a.reasoning||"medium")) o.selected=true; return o;}));
    const fb=el("textarea",{placeholder:a.role==="REVIEWER"?"建议留空：Reviewer 不静默降级":"每行一个，按顺序尝试",
      oninput:e=>{a.fallbacks=e.target.value.split("\n").map(s=>s.trim()).filter(Boolean); changed();}});
    fb.value=(a.fallbacks||[]).join("\n");
    box.append(el("div",{class:"card"},
      el("div",{class:"title"},el("b",{},id),el("span",{class:"badge "+a.role},a.role)),
      el("div",{class:"hint"},ROLE_CN[a.role]||"", a.executor==="opencode"?"；模型通过 OpenCode --model 传入":""),
      el("div",{class:"row"},el("label",{},"厂商"),prov,el("label",{},"推理强度"),reas),
      el("div",{class:"row"},el("label",{},"主模型（优先）"),model,
        el("button",{onclick:()=>testModel(a.model,a.reasoning,out)},"测试"),
        el("button",{title:"选择能力最强的免费 OpenRouter 模型",onclick:()=>applyRecommended(a,out)},"推荐")),
      el("div",{class:"row"},el("label",{},"备用模型"),fb),
      el("div",{class:"row"},el("button",{onclick:async()=>{for(const m of [a.model,...(a.fallbacks||[])]) await testModel(m,a.reasoning,out);}},"依次测试全部"),out)
    ));
  }
}

function renderRouting(){
  const box=document.getElementById("routing"); box.innerHTML="";
  cfg.developer_routing = cfg.developer_routing || {};
  for (const k of ["simple","complex"]) {
    const out=el("div",{class:"result"});
    const inp=el("input",{class:"model",value:cfg.developer_routing[k]||"",autocomplete:"off",
      oninput:e=>{cfg.developer_routing[k]=e.target.value.trim(); changed();}});
    attachPicker(inp, ()=>"DEVELOPER", ()=>(cfg.developer_routing[k]||"openrouter/").split("/")[0], v=>{cfg.developer_routing[k]=v; changed();});
    box.append(el("div",{class:"row"},el("label",{},k==="simple"?"简单任务":"复杂任务"),inp,
      el("button",{onclick:()=>testModel(cfg.developer_routing[k],"medium",out)},"测试"),out));
  }
  box.append(el("div",{class:"hint"},"任务被规划为 simple / complex 时，这里配置的模型会覆盖 Developer 主模型；留空则使用主模型。看板会显示实际使用的模型。"));
}

function renderOpenCode(){
  const box=document.getElementById("opencode"); box.innerHTML="";
  cfg.opencode = cfg.opencode || {auto_approve:true, model_map:{}};
  const oc=cfg.opencode; oc.model_map = oc.model_map || {};
  const cb=el("input",{type:"checkbox",onchange:e=>{oc.auto_approve=e.target.checked; changed();}});
  cb.checked = oc.auto_approve !== false;
  const ta=el("textarea",{placeholder:"deepseek/deepseek-flash = deepseek/deepseek-v4-flash",
    oninput:e=>{ const m={}; e.target.value.split("\n").forEach(l=>{ const [a,b]=l.split("=").map(x=>x&&x.trim());
      if(a&&b) m[a]=b; }); oc.model_map=m; changed(); }});
  ta.value = Object.entries(oc.model_map).map(([a,b])=>`${a} = ${b}`).join("\n");
  box.append(el("div",{class:"row"},cb,el("span",{},"自动批准工具权限（--auto，只在一次性 worktree 里运行）")),
    el("div",{class:"row"},el("label",{},"模型名映射"),ta),
    el("div",{class:"hint"},"OpenCode 的模型名和上面不一样时才需要填，每行「上面的模型 = OpenCode 的模型」。用 ai-dev-team opencode-check 检查。"));
}

function renderProviders(){
  const tb=document.getElementById("providers"); tb.innerHTML="";
  for (const [name,p] of Object.entries(cfg.providers||{})) {
    const k=S.keys[name]||{}; const has=k.source==="env"||k.source==="file";
    const status = k.source==="env" ? el("span",{class:"ok"},"✓ 已设置（环境变量）")
                 : k.source==="file" ? el("span",{class:"ok"},"✓ 已保存") : el("span",{class:"warn"},"✕ 未设置");
    const keyIn=el("input",{type:"password",placeholder:"粘贴 Key",autocomplete:"off",style:"width:150px"});
    const saveKey=async()=>{ if(!keyIn.value){ keyIn.focus(); toast("先粘贴 Key"); return; }
      try{ S=await api("/api/key",{name:p.api_key_env,value:keyIn.value,config:cfg}); toast("✓ "+name+" 的 Key 已保存");
        renderProviders(); validateSoon(); }
      catch(e){ toast("✕ "+e.message); } };
    keyIn.addEventListener("keydown",e=>{ if(e.key==="Enter") saveKey(); });
    const editor=el("span",{class:"keyedit"},keyIn,el("button",{onclick:saveKey},"保存 Key"));
    const actions=el("td",{});
    if(has){
      editor.style.display="none";
      const replace=el("button",{onclick:()=>{ replace.style.display="none"; editor.style.display=""; keyIn.focus(); }},"更换 Key");
      actions.append(replace, editor);
      if(k.source==="file") actions.append(el("button",{onclick:async()=>{
        if(!confirm("删除 "+name+" 的 Key？")) return;
        S=await api("/api/key",{name:p.api_key_env,delete:true,config:cfg}); toast(name+" 的 Key 已删除"); renderProviders(); validateSoon(); }},"删除 Key"));
    } else actions.append(editor);
    actions.append(el("button",{class:"danger",onclick:()=>removeProvider(name,p,k)},"删除厂商"));
    tb.append(el("tr",{"data-name":name},
      el("td",{},el("b",{},name)),
      el("td",{},el("input",{value:p.api_key_env||"",style:"width:200px",oninput:e=>{p.api_key_env=e.target.value.trim(); changed();}})),
      el("td",{},el("input",{value:p.api_base||"",style:"width:260px",placeholder:"留空用默认",
        oninput:e=>{const v=e.target.value.trim(); if(v) p.api_base=v; else delete p.api_base; changed();}})),
      el("td",{},status),
      actions));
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
  const row=el("div",{class:"row"});
  for (const [k,lab] of F) row.append(el("label",{},lab),
    el("input",{type:"number",value:cfg.defaults[k]??"",style:"width:90px",
      oninput:e=>{cfg.defaults[k]=e.target.value===""?undefined:Number(e.target.value); changed();}}));
  box.append(row);
}

function renderAll(){
  renderAgents(); renderRouting(); renderOpenCode(); renderProviders(); renderDefaults(); refreshDatalist();
  renderChecks(S.errors,S.warnings); }

async function load(){ S=await api("/api/state"); cfg=structuredClone(S.config); setDirty(false); renderAll(); }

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
  tr.scrollIntoView({block:"center",behavior:"smooth"}); tr.style.background="#fff4c2";
  setTimeout(()=>tr.style.background="",2500);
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
    out.textContent=`已删除：事件 ${r.events} 条、用量 ${r.model_usage} 条、调用记录 ${r.calls} 条。`;
    toast("历史数据已清理");
  }catch(e){ out.textContent="清理失败："+e.message; toast("✕ "+e.message); }
};
window.addEventListener("beforeunload",e=>{ if(dirty){ e.preventDefault(); e.returnValue=""; } });
load().catch(e=>document.body.innerHTML="<p style='padding:24px'>无法加载："+e.message+"<br>请用命令行打印的完整链接打开。</p>");
loadLive(); setInterval(loadLive, 5000);
