'use strict';
const $=id=>document.getElementById(id), form=$('submit'), cfg=$('config').elements;
const reportForm=$('report-config'), reportFields=reportForm.elements;
const morningForm=$('morning-config'), morningFields=morningForm.elements, morningSection=$('morning');
const reportDefaults={title:'论文日报',subtitle:'研究速读',intro:'',outro:'',show_links:true,show_figures:true,
 sections:['速读','方法','实验','边界'],sort:'input',max_articles:0,default_instructions:''};
const morningDefaults={enabled:false,schedule:'07:00',window_hours:24,max_items:15,delivery:'local',network:'system',proxy_url:'',
 sources:{arxiv:true,hf:true,github:true,hn:true,official:true,custom:false,wechat:false},custom_rss:[],wechat_rss:[]};
const icons={wechat:'M15.8 9C15.3 5.9 12.6 4 9 4S2 6.4 2 10c0 2 1 3.4 2.6 4.6L4 17l3.4-1.4 2 .3 M6.5 9h.1m4.3 0h.1 M22 14.5c0-3-2.6-5.2-6-5.2s-6 2.2-6 5.2 2.6 5.2 6 5.2l2-.3 2.8 1-.6-2c1.1-.9 1.8-2.3 1.8-3.9z M14 14h.1m3.7 0h.1',model:'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M2 9h3m-3 6h3m4 4v3m6-3v3m4-13h3m-3 6h3',home:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',book:'M3 4q4-2 9 1 5-3 9-1v16q-4-2-9 0-5-2-9 0z M12 5v15',file:'M5 3h10l4 4v14H5z M14 3v5h5 M8 12h8 M8 16h6',gear:'M3 7h4m4 0h10M3 17h10m4 0h4M11 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0M17 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0',arrow:'M4 12h16m-6-6 6 6-6 6',tray:'M3 13 7 4h10l4 9v7H3z M3 13h5l1 3h6l1-3h5',morning:'M4 16V8l8-4 8 4v8l-8 4z M8 10h8 M8 14h5'};
const svg=name=>`<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${icons[name]}"/></svg>`;
icons.sidebar='M4 5h16v14H4z M9 5v14';
document.querySelectorAll('[data-icon]').forEach(i=>i.innerHTML=svg(i.dataset.icon));
const sidebar=$('desk-sidebar'),sidebarToggle=$('sidebar-toggle'),sidebarResizer=$('sidebar-resizer'),workbenchNav=$('workbench-nav'),taskNav=$('task-nav');
const sidebarMin=176,sidebarMax=420,sidebarCollapsedWidth=68,sidebarWidthKey='paperdesk-sidebar-width',sidebarCollapsedKey='paperdesk-sidebar-collapsed',taskNavKey='paperdesk-task-nav-open';
const clamp=(value,min,max)=>Math.max(min,Math.min(max,value));
function setSidebarWidth(value,persist=true){
 const width=Math.round(clamp(Number(value)||224,sidebarMin,sidebarMax));
 document.documentElement.style.setProperty('--paperdesk-sidebar-width',`${width}px`);
 sidebarResizer.setAttribute('aria-valuenow',String(width));
 if(persist)localStorage.setItem(sidebarWidthKey,String(width));
}
function setSidebarCollapsed(collapsed,persist=true){
 sidebar.classList.toggle('sidebar-collapsed',collapsed);
 const width=collapsed?sidebarCollapsedWidth:clamp(Number(localStorage.getItem(sidebarWidthKey))||224,sidebarMin,sidebarMax);
 document.documentElement.style.setProperty('--paperdesk-sidebar-width',`${width}px`);
 sidebarResizer.setAttribute('aria-valuenow',String(width));
 sidebarToggle.setAttribute('aria-expanded',String(!collapsed));
 sidebarToggle.title=collapsed?'展开侧栏':'收起侧栏';
 sidebarToggle.setAttribute('aria-label',sidebarToggle.title);
 if(persist)localStorage.setItem(sidebarCollapsedKey,collapsed?'1':'0');
}
function setTaskNavOpen(open,persist=true){
 taskNav.hidden=!open;
 workbenchNav.setAttribute('aria-expanded',String(open));
 workbenchNav.title=open?'收起项目与任务':'展开项目与任务';
 if(persist)localStorage.setItem(taskNavKey,open?'1':'0');
}
setSidebarWidth(localStorage.getItem(sidebarWidthKey)||224,false);
setSidebarCollapsed(localStorage.getItem(sidebarCollapsedKey)==='1',false);
setTaskNavOpen(localStorage.getItem(taskNavKey)!=='0',false);
sidebarToggle.onclick=()=>setSidebarCollapsed(!sidebar.classList.contains('sidebar-collapsed'));
let resizingSidebar=null;
function stopSidebarResize(e){
 if(!resizingSidebar)return;
 if(e?.pointerId!=null&&e.pointerId!==resizingSidebar.pointerId)return;
 const activeResize=resizingSidebar;
 resizingSidebar=null;
 document.body.classList.remove('sidebar-resizing');
 try{if(sidebarResizer.hasPointerCapture(activeResize.pointerId))sidebarResizer.releasePointerCapture(activeResize.pointerId)}catch{}
}
function beginSidebarResize(e){
 if(resizingSidebar||window.matchMedia('(max-width:850px)').matches||sidebar.classList.contains('sidebar-collapsed'))return;
 e.preventDefault();e.stopPropagation();
 const current=parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--paperdesk-sidebar-width'))||224;
 resizingSidebar={pointerId:e.pointerId,startX:e.clientX,startWidth:current};
 document.body.classList.add('sidebar-resizing');
 try{sidebarResizer.setPointerCapture(e.pointerId)}catch{}
}
function updateSidebarResizeCursor(e){
 const rect=sidebar.getBoundingClientRect();
 const available=!window.matchMedia('(max-width:850px)').matches&&!sidebar.classList.contains('sidebar-collapsed');
 const inRange=available&&e.clientY>=rect.top&&e.clientY<=rect.bottom&&e.clientX>=rect.right-20&&e.clientX<=rect.right+20;
 sidebar.classList.toggle('sidebar-edge-hover',inRange&&!resizingSidebar);
}
function resizeSidebarFromPointer(e){
 if(!resizingSidebar||e.pointerId!==resizingSidebar.pointerId)return;
 setSidebarWidth(resizingSidebar.startWidth+(e.clientX-resizingSidebar.startX));
}
sidebarResizer.addEventListener('pointerdown',beginSidebarResize);
sidebar.addEventListener('pointerdown',e=>{
 if(e.target===sidebarResizer||e.target.closest('button,a,input,select,textarea,summary'))return;
 if(e.clientX>=sidebar.getBoundingClientRect().right-20)beginSidebarResize(e);
},true);
document.addEventListener('pointermove',updateSidebarResizeCursor);
document.addEventListener('pointermove',resizeSidebarFromPointer);
document.addEventListener('pointerup',stopSidebarResize);
document.addEventListener('pointercancel',stopSidebarResize);
window.addEventListener('blur',()=>{sidebar.classList.remove('sidebar-edge-hover');stopSidebarResize()});
sidebarResizer.addEventListener('lostpointercapture',stopSidebarResize);
sidebarResizer.addEventListener('keydown',e=>{
 if(window.matchMedia('(max-width:850px)').matches||sidebar.classList.contains('sidebar-collapsed'))return;
 const current=parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--paperdesk-sidebar-width'))||224;
 if(e.key==='ArrowLeft'||e.key==='ArrowRight'||e.key==='Home'||e.key==='End')e.preventDefault();
 if(e.key==='ArrowLeft')setSidebarWidth(current-16);
 if(e.key==='ArrowRight')setSidebarWidth(current+16);
 if(e.key==='Home')setSidebarWidth(sidebarMin);
 if(e.key==='End')setSidebarWidth(sidebarMax);
});
function setNight(on){
 document.documentElement.classList.toggle('dark',on);
 $('desk-theme').setAttribute('aria-pressed',String(on));$('desk-theme').textContent=on?'日间':'夜间';
 $('reading').classList.toggle('night',on);
}
setNight(matchMedia('(prefers-color-scheme:dark)').matches);
$('desk-theme').onclick=()=>setNight(!document.documentElement.classList.contains('dark'));
const names={local:'仅本地',draft:'微信草稿',publish:'公开发表',queued:'等待精读',reading:'正在精读',paused:'已暂停',done:'已完成',failed:'未完成',partial:'部分成功',pending:'待处理',published:'已发表',duplicate:'已读，跳过',downloaded:'已下载',ingested:'已入库',drafted:'已上传草稿',ready:'待投递',checking:'微信处理中',blocked:'投递受阻',uncertain:'待核对回执',rejected:'发表未通过',writing:'正在投递',limit_reached:'达到上限',waiting:'等待答复',stopped:'已叫停',running:'生成中',succeeded:'已完成',interrupted:'已中断',empty:'暂无内容'};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const badge=s=>`<span class="badge ${['blocked','uncertain','rejected','failed','partial','paused'].includes(s)?'warn':['queued','checking','reading'].includes(s)?'busy':''}">${esc(names[s]||s)}</span>`;
const empty=(title,info)=>`<div class="empty"><i>${svg('tray')}</i><b>${title}</b>${info}</div>`;
const btn=(a,v,t)=>`<button class="text" data-${a}="${esc(v)}">${t}</button>`;
let state,kind='links',timer,page='home',refreshing=false,libraryPage=1,filter='all',selectedTaskId=sessionStorage.getItem('paperdesk-task')||'';
const readingPositions=new Map();
if(/^#[a-f0-9]{64}$/.test(location.hash)){sessionStorage.setItem('desk',location.hash.slice(1));history.replaceState(null,'','/')}
function toast(text,err=false){$('toast').hidden=false;$('toast').textContent=text;$('toast').className=err?'err':'';clearTimeout(timer);timer=setTimeout(()=>$('toast').hidden=true,5200)}
async function api(path,data={}){
 const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-Desk-Key':sessionStorage.getItem('desk')||''},body:JSON.stringify(data)});
 const v=await r.json();if(!r.ok)throw Error(v.error||'请求未完成');return v;
}
const read=f=>new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=()=>reject(Error('无法读取文件'));reader.readAsDataURL(f)});
function show(next){page=next;document.querySelectorAll('.screen').forEach(e=>e.hidden=e.id!==page);document.querySelectorAll('nav button').forEach(e=>e.classList.toggle('on',e.dataset.page===page));[$('heading').textContent,$('eyebrow').textContent]=({home:['论文工作台','RESEARCH DESK'],library:['论文库','LIBRARY'],reports:['每日简报','DAILY DIGEST'],models:['模型与 API','MODEL CONNECTION'],wechat:['微信公众号','WECHAT OFFICIAL ACCOUNT'],morning:['AI 综合早报','AI MORNING BRIEF'],settings:['自动化设置','AUTOMATION']})[page];window.scrollTo(0,0)}
function select(k){kind=k;for(const el of document.querySelectorAll('[data-kind]')){el.classList.toggle('on',el.dataset.kind===k);$(el.dataset.kind).hidden=el.dataset.kind!==k}
 $('hint').textContent=({links:'最多 20 篇，自动跳过已读论文',pdf:'上传文件默认不投递到微信',topic:'按最新提交排序，建议使用英文'})[k];form.elements.share.checked=k!=='pdf';}
const taskChat=typeof setupTaskChat==='function'?setupTaskChat():{sync(){},open(){toast('请在空闲时重启服务以启用任务对话',true)}}, wxCenter=setupWechat(), draftPreview=setupPreview();
function scheduleConsent(){
 const mode=state.settings.mode, needed=cfg.daily.checked&&mode!=='local';
 $('schedule-mode').textContent='已保存投递方式：'+names[mode]+'。如需更改，请前往「微信公众号」。';
 $('schedule-consent').hidden=!needed;cfg.agree.required=needed;
 $('schedule-agree').textContent=mode==='publish'?'我授权每日检索结果无需逐篇确认即可公开发表。':'我授权将每日检索结果上传至公众号草稿箱。';
}
cfg.daily.onchange=()=>{cfg.agree.checked=false;scheduleConsent()};
let reportDirty=false;
function loadReportConfig(value){
 const c={...reportDefaults,...(value||{})};
 for(const key of ['title','subtitle','intro','outro','default_instructions','sort','max_articles'])reportFields[key].value=c[key]??reportDefaults[key];
 for(const key of ['show_links','show_figures'])reportFields[key].checked=c[key]!==false;
 for(const input of reportForm.querySelectorAll('input[name="sections"]'))input.checked=(c.sections||[]).includes(input.value);
 reportDirty=false;
}
function reportData(){
 return {title:reportFields.title.value.trim(),subtitle:reportFields.subtitle.value.trim(),intro:reportFields.intro.value,
  outro:reportFields.outro.value,default_instructions:reportFields.default_instructions.value,
  show_links:reportFields.show_links.checked,show_figures:reportFields.show_figures.checked,
  sections:[...reportForm.querySelectorAll('input[name="sections"]:checked')].map(x=>x.value),
  sort:reportFields.sort.value,max_articles:Number(reportFields.max_articles.value||0)};
}
let morningDirty=false;
function loadMorning(value){
 const c={...morningDefaults,...(value||{}),sources:{...morningDefaults.sources,...((value||{}).sources||{})}};
 morningFields.enabled.checked=Boolean(c.enabled);
 morningFields.schedule.value=c.schedule||morningDefaults.schedule;
 morningFields.window_hours.value=c.window_hours||morningDefaults.window_hours;
 morningFields.max_items.value=c.max_items||morningDefaults.max_items;
 morningFields.delivery.value=c.delivery||morningDefaults.delivery;
 morningFields.network.value=c.network||morningDefaults.network;
 morningFields.proxy_url.value=c.proxy_url||morningDefaults.proxy_url;
 for(const input of morningForm.querySelectorAll('input[name="sources"]'))input.checked=Boolean(c.sources[input.value]);
 morningFields.custom_rss.value=(c.custom_rss||[]).join('\n');
 morningFields.wechat_rss.value=(c.wechat_rss||[]).join('\n');
 morningDirty=false;
}
function lines(value){return String(value||'').split(/\r?\n/).map(x=>x.trim()).filter(Boolean)}
function morningData(){
 const sources={};
 for(const input of morningForm.querySelectorAll('input[name="sources"]'))sources[input.value]=input.checked;
 return {enabled:morningFields.enabled.checked,schedule:morningFields.schedule.value,
  window_hours:Number(morningFields.window_hours.value),max_items:Number(morningFields.max_items.value),
  delivery:morningFields.delivery.value,network:morningFields.network.value||morningDefaults.network,
  proxy_url:morningFields.proxy_url.value.trim(),sources,custom_rss:lines(morningFields.custom_rss.value),
  wechat_rss:lines(morningFields.wechat_rss.value),revision:state?.morning?.revision||''};
}
function morningHtmlDocument(r){
 const title=esc(r.title||'AI 综合早报');
 return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title></head><body style="margin:0;padding:24px 12px;background:#eef3f9"><div style="max-width:760px;margin:0 auto;background:#fff;box-shadow:0 6px 24px #0b1f3a18;overflow:hidden">${r.html}</div></body></html>`;
}
function confirmMorningDraft(path){
 return window.confirm(path==='morning/resubmit'
  ?'重新提交本期 AI 综合早报会创建一份新的草稿，不会删除旧草稿，也不会公开发表。是否继续？'
  :'将当前 AI 综合早报上传到微信公众号草稿箱，不会公开发表。是否继续？');
}
async function sendMorningDraft(path,id){
 const r=await api(path,{id});
 await refresh(false,true);
 if(r.state==='uncertain')toast(r.error||'待核对回执',true);
 else toast(r.draft_id?'已创建微信公众号草稿':r.error||`已安排推送：${names[r.state]||r.state}`,Boolean(r.error&&!r.draft_id));
 return r;
}
function renderMorning(s){
 const m=s.morning||{}, run=m.latestRun||null, reports=m.reports||[];
 const status=[];
 if(m.busy)status.push('<span class="badge busy">生成中</span>');
 if(m.deliveryBusy)status.push('<span class="badge busy">投递中</span>');
 if(!m.busy&&!m.deliveryBusy&&run)status.push(badge(run.state));
 status.push(m.wechatReady?'<span class="badge">公众号可用</span>':'<span class="badge warn">公众号未配置</span>');
 status.push(m.config?.enabled?`<span class="badge">每天 ${esc(m.config.schedule||'07:00')}</span>`:'<span class="badge">自动生成未开启</span>');
 $('morning-status').innerHTML=status.join('');
 let progress='尚未运行。点击“立即生成早报”后，这里会显示当前进度。';
 if(run){
  progress=`${run.stage?`[${run.stage}] `:''}${run.message||names[run.state]||run.state||''}`;
  if(run.model_error)progress+=` · 模型筛选已降级：${run.model_error}`;
  const sourceErrors=(run.errors||[]).map(x=>x&&typeof x==='object'?[x.source,x.error].filter(Boolean).join('：'):String(x||'')).filter(Boolean);
  if(sourceErrors.length)progress+=` · 来源提示：${sourceErrors.join('；')}`;
 }
 $('morning-progress').textContent=progress;
 $('morning-progress').classList.toggle('error',Boolean(run&&['failed','interrupted'].includes(run.state)));
 $('morning-run').disabled=Boolean(m.busy||m.deliveryBusy);
 $('morning-run').textContent=m.busy?'正在生成…':'立即生成早报';
 $('morning-latest').disabled=!reports.length;
 if(!morningDirty)$('morning-config-hint').textContent=m.wechatReady?'保存后只影响后续早报，不会公开发表。':'尚未配置微信公众号；草稿投递会先受阻，早报仍会保存在本地。';
 const logs=(run?.logs||[]).map(x=>`<div class="morning-log-row"><time>${esc(x.time)}</time><b>${esc(x.stage)}</b><span>${esc(x.message)}</span></div>`).join('');
 const logHtml=logs||empty('暂无执行日志','点击“立即生成早报”后，这里会实时显示检索、筛选、封面和投递过程。');
 updateRows('morning-log',logHtml);
 const logBox=$('morning-log');if(logBox.scrollHeight-logBox.clientHeight<180)logBox.scrollTop=logBox.scrollHeight;
 const rows=reports.map(r=>{
  const meta=[r.day,r.count?`${r.count} 条精选`:'',r.model_used?'模型精选':'规则精选',r.created].filter(Boolean).join(' · ');
  const actions=[`<button type="button" class="text" data-morning-preview="${esc(r.id)}">公众号预览</button>`,`<button type="button" class="text" data-morning-download="${esc(r.id)}">下载 HTML</button>`];
  const pending=r.state==='uncertain'||r.state==='writing';
  if(r.draft_id){
   actions.push(`<button type="button" class="text" data-morning-resubmit="${esc(r.id)}"${r.canResubmit&&!pending?'':' disabled'}>重新提交到草稿箱</button>`);
  }else if(!pending&&!r.empty){
   if(r.canRetry)actions.push(`<button type="button" class="text" data-morning-retry="${esc(r.id)}">重试推送</button>`);
   else if(r.canPush)actions.push(`<button type="button" class="text" data-morning-push="${esc(r.id)}">推送到草稿箱</button>`);
   else if(m.deliveryBusy)actions.push('<span class="badge busy">投递中</span>');
   else if(!m.wechatReady)actions.push('<span class="badge warn">请先配置公众号</span>');
  }
  const stateBadge=badge(pending?r.state:r.empty?'empty':r.draft_id?'drafted':r.state);
  return `<div class="job"><div class="row"><div class="info"><b>${esc(r.title)}</b><small>${esc(meta)}</small></div>${stateBadge}<span class="morning-history-actions">${actions.join('')}</span></div>${r.error?`<p class="morning-error">${esc(r.error)}</p>`:''}</div>`;
 }).join('');
 updateRows('morning-reports',rows||empty('早报归档为空','首期 AI 综合早报生成后，将在这里显示投递回执。'));
}
function init(s){for(const key of ['topic','count','start','cut'])cfg[key].value=s.settings[key];cfg.daily.checked=s.settings.daily;cfg.agree.checked=false;select(kind);loadReportConfig(s.reportConfig);if(!morningDirty)loadMorning(s.morning?.config)}
function books(list){return list.map(p=>`<div class="row book"><span class="tile">${svg('book')}</span><div class="info"><b>${esc(p.title)}</b><small>${esc([p.year,p.ref].filter(Boolean).join(' · '))}</small></div>${btn('sample',p.slug,'速览')}${btn('note',p.slug,'精读笔记')}</div>`).join('')}
// Skip identical polls. Match the action as well as the paper when rows change.
function updateRows(id,html){
 const box=$(id),active=document.activeElement;
 if(box.rendered===html)return;
 const restore=box.contains(active)&&active.matches('button')?JSON.stringify(active.dataset):null;
 box.innerHTML=html;box.rendered=html;
 if(restore)Array.from(box.querySelectorAll('button')).find(b=>JSON.stringify(b.dataset)===restore)?.focus({preventScroll:true});
}
function renderLibrary(){
 if(!state)return;
 const q=$('search').value.trim().toLowerCase(),rows=state.library.filter(p=>[p.title,p.year,p.ref].join(' ').toLowerCase().includes(q));
 if($('order').value==='year')rows.sort((a,b)=>(b.year||0)-(a.year||0));
 if($('order').value==='title')rows.sort((a,b)=>a.title.localeCompare(b.title,'zh-CN'));
 const size=25,pages=Math.max(1,Math.ceil(rows.length/size));libraryPage=Math.max(1,Math.min(libraryPage,pages));
 const start=(libraryPage-1)*size;
 $('total').parentElement.hidden=!rows.length;
 $('total').textContent=`${rows.length} 篇 · 第 ${libraryPage} / ${pages} 页`;
 for(const b of document.querySelectorAll('[data-library-page]')){
  b.hidden=pages===1;b.disabled=b.dataset.libraryPage==='prev'?libraryPage===1:libraryPage===pages;
 }
 updateRows('list',books(rows.slice(start,start+size))||(q?empty('暂无匹配论文','试试其他标题、年份或编号。'):empty('论文库为空','通过审查的笔记会自动出现在这里。')));
}
$('search').oninput=$('order').onchange=()=>{libraryPage=1;renderLibrary()};
$('dense').onclick=()=> $('dense').setAttribute('aria-pressed',String($('list').classList.toggle('dense')));
let refillOnly=false;
function refillable(j){
 return !j.ask&&j.batch&&['partial','failed'].includes(j.state)?j.items.flatMap((x,i)=>x.state==='failed'?[i]:[]):[];
}
function taskLabel(j){return j.title||j.label||'未命名任务'}
function selectTask(id){
 selectedTaskId=id||'';
 if(selectedTaskId)sessionStorage.setItem('paperdesk-task',selectedTaskId);else sessionStorage.removeItem('paperdesk-task');
 if(state){renderJobs(state.jobs);show('home');requestAnimationFrame(()=>Array.from(document.querySelectorAll('[data-job]')).find(node=>node.dataset.job===selectedTaskId)?.scrollIntoView({block:'center',behavior:'smooth'}));}
}
function renderWorkspace(s){
 const projects=(s.projects||[]).filter(p=>!p.deleted), select=$('task-project');
 const current=select.value||'default';
 select.replaceChildren(...projects.filter(p=>!p.archived).map(p=>new Option(`${p.name} · ${p.taskCount||0} 个任务`,p.id)));
 if(projects.some(p=>p.id===current&&!p.archived))select.value=current;
 if(!select.value&&projects[0])select.value=projects[0].id;
 const status=j=>names[j.state]||j.state;
 const taskRow=(j,action='archive')=>{const restore=action==='restore', deleted=action==='restore-deleted';return `<div class="task-nav-row"><button type="button" class="task-link ${selectedTaskId===j.id?'on':''}" data-task="${esc(j.id)}" title="${esc(taskLabel(j))}"><span>${esc(taskLabel(j))}</span><small>${esc(status(j))}</small></button><button type="button" class="task-action" data-task-action="${action}" data-task-id="${esc(j.id)}" title="${restore?'恢复归档':deleted?'恢复已删除任务':'归档任务'}" aria-label="${restore?'恢复归档':deleted?'恢复已删除任务':'归档任务'}">${restore||deleted?'↶':'−'}</button>${deleted?'':`<button type="button" class="task-action danger" data-task-action="delete" data-task-id="${esc(j.id)}" title="软删除任务" aria-label="软删除任务">×</button>`}</div>`};
 const active=(s.projects||[]).filter(p=>!p.deleted&&!p.archived).map(p=>{
  const rows=(p.tasks||[]).filter(j=>!j.archived&&!j.deleted).map(j=>taskRow(j)).join('');
  return `<section class="project-group"><div class="project-title"><span>${esc(p.name)}</span><span class="project-meta"><small>${p.taskCount||0}</small><button type="button" class="project-action" data-project-action="rename" data-project-id="${esc(p.id)}" title="\u91cd\u547d\u540d\u9879\u76ee" aria-label="\u91cd\u547d\u540d\u9879\u76ee">\u6539\u540d</button></span></div>${rows||'<small class="project-empty">\u8fd8\u6ca1\u6709\u4efb\u52a1</small>'}</section>`;
 }).join('');
 const archived=(s.projects||[]).filter(p=>!p.deleted).flatMap(p=>(p.tasks||[]).filter(j=>j.archived&&!j.deleted).map(j=>({...j,projectName:p.name})));
 $('projects-nav').innerHTML=active||'<small class="project-empty">暂无项目</small>';
 $('deleted-nav').innerHTML=(s.deletedTasks||[]).length?`<div class="project-title"><span>已删除</span><small>${s.deletedTasks.length}</small></div>${s.deletedTasks.map(j=>taskRow(j,'restore-deleted')).join('')}`:'';
 const archive=archived.length?`<details class="task-archive"><summary>已归档 <small>${archived.length}</small></summary>${archived.map(j=>taskRow(j,'restore')).join('')}</details>`:'';
 $('projects-nav').insertAdjacentHTML('beforeend',archive);
 $('deleted-nav').hidden=!(s.deletedTasks||[]).length;
 if(selectedTaskId&&!s.jobs.some(j=>j.id===selectedTaskId&&!j.deleted)){
  selectedTaskId='';
  sessionStorage.removeItem('paperdesk-task');
 }
}
async function changeTask(action,id,button){
 const text={archive:'归档后任务仍会保留全部笔记和日报数据。确认归档？',delete:'仅从任务列表移除，不会删除论文、笔记、日报或原图。确认软删除？'}[action];
 if(text&&!window.confirm(text))return;
 await busy(button,async()=>{
  await api(`task/${action}`,{id});
  if(selectedTaskId===id&&action==='delete')selectTask('');
  await refresh(false,true);toast({archive:'任务已归档',restore:'任务已恢复',delete:'任务已软删除'}[action]||'任务已更新');
 });
}
async function renameProject(id,button){
 const project=(state?.projects||[]).find(p=>p.id===id);
 const name=window.prompt('\u9879\u76ee\u540d\u79f0',project?.name||'');
 if(name===null)return;
 await busy(button,async()=>{
  const r=await api('project/rename',{id,name});
  await refresh(false,true);
  if($('task-project'))$('task-project').value=r.project.id;
  toast('\u9879\u76ee\u5df2\u91cd\u547d\u540d');
 });
}
function renderJob(j){
 const failed=refillable(j), active=j.refill?.indices||[], c=j.counts;
 const action=['partial','failed'].includes(j.state)||j.next&&j.state==='queued'?'修改并续做':j.state==='paused'?'答复 / 续做':'任务对话';
 const retry=(indices,label)=>btn('refill',JSON.stringify({id:j.id,batch:j.batch,version:j.chatVersion,state:j.state,indices}),label);
 const summary=c?.total?`共 ${c.total} 篇 · 通过 ${c.published} · 已读跳过 ${c.duplicate} · 失败 ${c.failed}`:'';
 const rows=j.items.map((x,i)=>{
  const selected=active.includes(i)&&!['published','duplicate'].includes(x.state);
  if(refillOnly&&!selected&&!failed.includes(i))return '';
  const grade=x.review?.grade, label={minor:'审查通过 · 建议',blocker:'审查阻断',clear:'审查通过'}[grade];
  const review=label?`<small class="review ${grade==='blocker'?'blocker':''}">${label}${x.review.detail?'：'+esc(x.review.detail):''}</small>`:'';
  const title=x.title==='等待获取论文'&&x.state==='failed'?'未获取到论文':x.title;
  const status=x.note?btn('note',x.note,x.state==='duplicate'?'查看已有笔记':'查看笔记'):badge(x.state);
  const progress=selected&&['queued','reading'].includes(j.state)?'<span class="badge busy">'+(x.state==='reading'?'正在补读':'待补读')+'</span>':status;
  return `<div class="row muted paper-row"><div class="info">${i+1}. ${esc(title)}${review}${x.error?`<small class="paper-error">${esc(x.error)}</small>`:''}</div>
   ${progress}${failed.includes(i)?retry([i],'补读此篇'):''}</div>`;
 }).join('');
 return `<div class="job ${selectedTaskId===j.id?'selected':''}" data-job="${esc(j.id)}" data-state="${esc(j.state)}"><div class="row"><div class="info"><b>${esc(taskLabel(j))}</b><small>${esc(j.created)} · ${esc(names[j.mode])}${j.scheduled?' · 定时检索':''}</small></div>
  ${j.ask?'<small>本地追问</small>':''}${badge(j.state)}${btn('thread',j.id,action)}</div>
  ${summary?`<div class="row batch-counts"><span>${summary}</span>${failed.length>1?retry(failed,`补读全部失败篇（${failed.length}）`):''}</div>`:''}
  ${rows}${j.message?`<p>${esc(j.message)}</p>`:''}</div>`;
}
function renderJobs(jobs){
 const visible=selectedTaskId?jobs.filter(j=>j.id===selectedTaskId):jobs.filter(j=>!j.deleted&&!j.archived);
 const pending=j=>refillable(j).length||(j.refill?.indices.filter(i=>!['published','duplicate'].includes(j.items[i]?.state)).length||0);
 const count=visible.reduce((n,j)=>n+pending(j),0);
 $('refill-filter').textContent=(refillOnly?'返回全部任务 · 补读中及待补读 ':'补读队列 · ')+count+' 篇';
 $('refill-filter').setAttribute('aria-pressed',String(refillOnly));
 const groups={all:visible,attention:visible.filter(j=>['paused','failed','partial','waiting','limit_reached'].includes(j.state)),active:visible.filter(j=>['reading','queued'].includes(j.state)),done:visible.filter(j=>j.state==='done')};
 for(const b of document.querySelectorAll('[data-filter]')){
  const key=b.dataset.filter;b.setAttribute('aria-pressed',String(!refillOnly&&filter===key));
  b.textContent=({all:'全部',attention:'待处理',active:'执行中',done:'已完成'})[key]+' '+groups[key].length;
 }
 updateRows('jobs',(refillOnly?visible.filter(pending):groups[filter]).map(renderJob).join('')||
  (refillOnly?empty('暂无待补读论文','已完成的笔记可以在论文库查看。'):selectedTaskId?empty('任务不可见','它可能已经被归档或软删除。'):jobs.length?empty('此状态下暂无任务',''):empty('还没有精读任务','提交论文后，可以在这里查看进度和审查结果。')));
}
$('refill-filter').onclick=()=>{if(state){refillOnly=!refillOnly;renderJobs(state.jobs)}};
function pendingBriefs(s){
 const waits=s.waiting||[];
 const blocks=waits.map(w=>{
  const paused=w.mode!=='local'&&w.mode!==s.settings.mode;
  const tasks=w.jobs.map(id=>s.jobs.find(j=>j.id===id)).filter(Boolean).map(j=>{
   const failed=refillable(j), titles=failed.map(i=>j.items[i].title).filter(Boolean);
   const refill=failed.length?btn('refill',JSON.stringify({id:j.id,batch:j.batch,version:j.chatVersion,state:j.state,indices:failed}),`补读 ${failed.length} 篇`):'';
   return `<div class="row book"><div class="info"><b>${esc(j.label)}</b><small>${esc(names[j.state])}${titles.length?' · '+esc(titles.join('、')):''}</small></div>${refill}${btn('thread',j.id,'任务对话')}</div>`;
  }).join('');
  return `<div class="job"><b>${esc(w.day||'待截稿')} · ${esc(names[w.mode])}</b><p>${paused?'渠道暂停。':''}${w.error?esc(w.error):w.jobs.length?'等待精读完成，暂不出刊。补读可能产生模型费用。':paused?'等待恢复投递。':'精读已完成，正在准备出刊。'}</p>${tasks}</div>`;
 });
 for(const [key,n] of Object.entries(s.pending)){
  if(!n||waits.some(w=>w.mode===key))continue;
  blocks.push(`<div class="row book"><b>${names[key]} · ${n} 篇${key!=='local'&&key!==s.settings.mode?'（已暂停）':''}</b>${btn('preview',key,'预览本期')}</div>`);
 }
 return blocks.join('')||empty('还没有待编入的内容','历史论文不会自动投递。可前往论文库查看速览。');
}
function render(s){
 if(!reportDirty)loadReportConfig(s.reportConfig);
 renderMorning(s);
 renderWorkspace(s);
 renderRebuild(s);
 taskChat.sync(s.jobs);
 renderEditions(s);
 const a=s.settings, activeJobs=s.jobs.filter(j=>!j.deleted&&!j.archived); $('schedule').textContent=activeJobs.some(j=>j.state==='paused')&&activeJobs.some(j=>j.state==='queued')?'有任务暂停，请先在「答复 / 续做」中处理，以免后续任务等待。':a.daily?`每天 ${a.start} · ${a.topic} · 最多 ${a.count} 篇` : '每日自动检索未开启';$('clock').textContent=s.now+'　北京时间';controls.online(s.service);$('warning').hidden=!s.health&&!s.fault;$('warning').textContent=s.fault||s.health;$('env').textContent=s.health||'已连接 SIA。模型配置与 PDF 工具检查通过，未发起付费调用。';renderModel(s);wxCenter.render(s);scheduleConsent();$('cut').textContent=a.cut;$('mode').textContent=names[a.mode];$('nlib').textContent=s.library.length;$('num').textContent=Object.values(s.pending).reduce((x,y)=>x+y,0)+' 篇待编入';$('njob').textContent=activeJobs.length||'';$('sharebox').hidden=a.mode==='local';$('sharebox').querySelector('span').textContent='加入每日简报（含论文原图）并'+(a.mode==='draft'?'上传到微信草稿箱':'在公众号公开发表');
 renderJobs(s.jobs);
 const today=s.editions?.find(x=>x.day===s.now.slice(0,10));$('today').hidden=!today;
 if(today)$('today').textContent=`今日总结 · ${today.count} 篇 ↗`;
 updateRows('recent',s.library.length?`<article class="panel"><h2>最近精读</h2>${books(s.library.slice(0,3))}</article>`:'');renderLibrary();
 updateRows('pending',pendingBriefs(s));
 const latest=s.reports.find(r=>r.draft_id);
 $('wx-latest').hidden=!latest;$('wx-latest').dataset.draft=latest?.id||'';
  $('issues').innerHTML=s.reports.map(r=>`<div class="job"><div class="row"><div class="info"><b>${esc(r.title)}</b><small>${names[r.mode]} · ${r.slugs.length} 篇 · 第 ${r.version||1} 版${r.manual_push?' · 手动推送':r.publish_id?' · 发表任务 '+esc(r.publish_id):r.draft_id?' · 草稿 '+esc(r.draft_id):''}</small></div>${badge(r.state)}${btn('issue',r.id,'阅读全文')}${btn('draft',r.id,'公众号预览')}${r.draft_id?'<span class="badge">已上传草稿</span>':r.state==='uncertain'?'<span class="badge warn">待核对回执</span>':btn('report-draft',r.id,'推送到草稿箱')}${['drafted','local'].includes(r.state)?btn('reissue',r.id.slice(0,10)+'|'+r.mode,'重新生成日报'):''}${r.state==='blocked'?btn('retry',r.id,'重试'):''}</div>${r.error?`<p>${esc(r.error)}</p>`:''}${/^https:\/\/mp\.weixin\.qq\.com\//.test(r.url)?`<a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">查看微信原文</a>`:''}</div>`).join('')||empty('日报归档为空','首期日报生成后，将在这里显示投递回执。');
}
const rebuildDay=$('reissue-day'), rebuildInfo=$('reissue-info'), rebuildButton=$('reissue-confirm');
let rebuildPlan=null;
function clearRebuild(message='',error=false){
 rebuildPlan=null;rebuildButton.hidden=true;rebuildInfo.textContent=message;rebuildInfo.className=error?'err':'';
}
rebuildDay.onchange=()=>clearRebuild();
function renderRebuild(s){
 const keys=new Set();
 for(const x of [...s.reports,...s.jobs]){
  if(!['draft','local'].includes(x.mode))continue;
  const day=(x.created||x.id).slice(0,10);
  keys.add(day+'|'+x.mode);
 }
 const sorted=[...keys].sort((a,b)=>b.slice(0,10).localeCompare(a.slice(0,10))||a.localeCompare(b));
 const stamp=JSON.stringify([sorted,s.wechat.revision,s.reports.map(r=>r.id)]);
 if(rebuildDay.dataset.stamp===stamp)return;
 const old=rebuildDay.value;rebuildDay.dataset.stamp=stamp;
 rebuildDay.replaceChildren(...sorted.map(key=>{const [day,mode]=key.split('|');return new Option(day+' · '+names[mode],key)}));
 if(keys.has(old))rebuildDay.value=old;
 rebuildDay.disabled=$('reissue-preview').disabled=!keys.size;
 clearRebuild(keys.size?'':'暂无可重建的本地或微信草稿日报。');
}
$('reissue-preview').onclick=e=>busy(e.currentTarget,async()=>{
 const key=rebuildDay.value, [day,mode]=key.split('|');
 clearRebuild('正在核对精读进度和原图…');
 try{
  const r=await draftPreview({rebuild:{day,mode}});
  if(!r||key!==rebuildDay.value)return;
  const x=r.rebuild;
  rebuildPlan={day,mode,token:x.token};
  rebuildInfo.textContent=`${day} · 原版 ${x.before} 篇 → 新版 ${x.count} 篇 · ${x.figures} 张原图。`+(mode==='draft'?`将为「${r.account}」新建草稿，不覆盖、不发表。`:'仅保存至本地。');
  rebuildButton.textContent=mode==='draft'?'重新生成并上传微信草稿':'重新生成本地日报';
  rebuildButton.hidden=false;
 }catch(err){clearRebuild(err.message,true)}
});
rebuildButton.onclick=e=>busy(e.currentTarget,async()=>{
 const plan=rebuildPlan;
 if(!plan||!window.confirm(rebuildInfo.textContent+' 确认生成？'))return;
 clearRebuild('正在生成…');
 try{
  const row=await api('issue/rebuild',{...plan,confirm:true});
  await refresh(false,true);
  const message=`${plan.day} · ${row.count} 篇已生成。`+(plan.mode==='draft'?'请在简报归档查看微信投递回执。':'已保存至简报归档。');
  clearRebuild(message);toast(message);
 }catch(err){clearRebuild(err.message+' 请先检查归档状态，再重新预览。',true)}
});
let refreshId=0, issueOrigin=null, editionOrigin=null, articleSequence=0;
const controls=setupService(()=>{refreshId++;refreshing=false});
async function refresh(reset=false,force=false){if(controls.paused()||refreshing&&!reset&&!force)return;refreshing=true;const id=++refreshId;try{const s=await api('state');if(id!==refreshId)return;if(!state||reset)init(s);if(state&&state.wechat.revision!==s.wechat.revision){cfg.agree.checked=false;form.elements.share.checked=false}if(!state&&s.new)show('models');state=s;render(s)}catch(e){if(id!==refreshId)return;$('warning').hidden=false;$('warning').textContent=e.message;controls.offline()}finally{if(id===refreshId)refreshing=false}}
function display(r,x){
 $('rt').textContent=x.sample?'单篇速览 · 不会投递':r.title;
 const root=$('content');root.innerHTML=r.html;
 if(r.cover){
  const box=document.createElement('div');box.className='issue-cover';
  box.innerHTML=`<img alt="PaperDesk 自动生成封面"><div class="row"><small>${r.fixed?'自动配图 · 微信投递使用固定图':'自动封面 · 1410 × 600 PNG'}</small><button class="text" type="button">下载封面</button></div>`;
  box.querySelector('img').src='data:image/png;base64,'+r.cover;
  box.querySelector('button').onclick=()=>{
   const blob=new Blob([Uint8Array.from(atob(r.cover),c=>c.charCodeAt(0))],{type:'image/png'});
   download(blob,'PaperDesk-'+(x.sample||x.issue||state.now.slice(0,10)+'-preview')+'.png');
  };
  root.prepend(box);
 }else if(r.coverError){const msg=document.createElement('small');msg.textContent=r.coverError;root.prepend(msg)}
 $('reader').showModal();$('reader').scrollTop=0;
}
function download(blob,name){
 const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),60000);
}
const editionDay=$('edition-day'), editionReader=$('edition-reader'), editionFrame=editionReader.querySelector('iframe');
function editionInfo(){
 const row=state.editions?.find(r=>r.day===editionDay.value);
 $('edition-info').textContent=row?row.count+' 篇精读 · '+row.images+' 张原图 · 全文检索与对照表'+(row.omitted?' · '+row.omitted+' 张图未嵌入':''):'首篇精读完成后，这里会自动生成当天的离线总结。';
}
function renderEditions(s){
 const list=s.editions||[], days=list.map(r=>r.day).join(',');
 if(editionDay.dataset.days!==days){
  const current=editionDay.value, latest=editionDay.selectedIndex<=0;
  editionDay.replaceChildren(...list.map(r=>new Option(r.day,r.day)));
  if(!latest&&list.some(r=>r.day===current))editionDay.value=current;
  editionDay.dataset.days=days;
 }
 editionDay.hidden=$('edition-actions').hidden=!list.length;
 $('edition-warning').hidden=!s.editionWarning;$('edition-warning').textContent=s.editionWarning||'';
 editionInfo();
}
editionDay.onchange=editionInfo;
async function getEdition(day,preview=false){
 const r=await fetch('/api/edition',{method:'POST',headers:{'Content-Type':'application/json','X-Desk-Key':sessionStorage.getItem('desk')||''},body:JSON.stringify({day,preview})});
 if(!r.ok)throw Error((await r.json()).error||'总结读取失败');
 if(!preview)return download(await r.blob(),'PaperDesk-'+day+'-精读总结.html');
 editionReader.dataset.day=day;$('edition-title').textContent=day+' 精读总结';
 editionFrame.srcdoc=await r.text();editionReader.showModal();
}
$('edition-open').onclick=e=>{editionOrigin=e.currentTarget;busy(e.currentTarget,()=>getEdition(editionDay.value,true))};
$('edition-save').onclick=e=>busy(e.currentTarget,()=>getEdition(editionDay.value));
$('edition-export').onclick=e=>busy(e.currentTarget,()=>getEdition(editionReader.dataset.day));
$('edition-close').onclick=()=>editionReader.close();
editionReader.onclose=()=>{editionFrame.removeAttribute('srcdoc');editionOrigin?.focus({preventScroll:true});editionOrigin=null};
$('edition-rebuild').onclick=e=>busy(e.currentTarget,async()=>{
 const day=editionDay.value;
 await api('edition',{day,rebuild:true});await refresh(false,true);toast(day+' 精读总结已更新');
});
async function article(slug,readingOrigin){
 const token=++articleSequence;
 const r=await api('note',{slug});
 if(token!==articleSequence)return;
 const root=$('reading'),view=Reading.render(r,window);
 root.innerHTML=view.html;root.showModal();root.scrollTop=0;
 root.querySelector('[data-op=theme]').textContent=root.classList.contains('night')?'日间':'夜间';
 const save=root.querySelector('[data-op=save]'),print=root.querySelector('[data-op=print]');
 print.disabled=save.disabled=true;
 const files=view.images.map(async(name,i)=>{
  const img=root.querySelector('[data-asset="'+i+'"]');
  try{const {data}=await api('asset',{slug,name});if(token!==articleSequence)return;img.src='data:image/'+name.split('.').pop().toLowerCase().replace('jpg','jpeg')+';base64,'+data;await img.decode()}
  catch{if(token===articleSequence&&img.isConnected){
   const slot=img.parentElement;slot.textContent='图片暂不可用，请查看原文。';slot.disabled=true;slot.removeAttribute('aria-label');
  }}
 });
 const snapshot=async()=>{
  const css=await Promise.all(['/reader.css','/katex.min.css'].map(async path=>{const res=await fetch(path);if(!res.ok)throw Error('无法读取样式');return res.text()}));
  if(token!==articleSequence||!root.open)return;
  const copy=root.cloneNode(true);copy.querySelector('.lightbox img').removeAttribute('src');
  copy.querySelectorAll('.readbar [disabled]').forEach(b=>b.disabled=false);
  download(new Blob([Reading.portable(copy.innerHTML,css.join('\n'),r.title)],{type:'text/html;charset=utf-8'}),slug+'-精读.html');
 };
 Reading.boot(root,{close:()=>{
  if(token!==articleSequence)return;
  articleSequence++;readingPositions.set(slug,root.scrollTop);root.close();
  readingOrigin.focus({preventScroll:true});
 },scroll:y=>readingPositions.set(slug,y),save:()=>busy(save,snapshot),pdf:async()=>{
  try{const {data}=await api('original',{slug});download(new Blob([Uint8Array.from(atob(data),ch=>ch.charCodeAt(0))],{type:'application/pdf'}),slug+'.pdf')}
  catch(e){window.alert(e.message)}
 }});
 root.scrollTop=readingPositions.get(slug)||0;
 // Release the opener immediately; only print/export must wait for the images.
 Promise.all(files).then(()=>{if(token===articleSequence&&root.open)save.disabled=print.disabled=false});
}
$('close').onclick=()=>$('reader').close();
$('reader').onclose=()=>{issueOrigin?.focus({preventScroll:true});issueOrigin=null};
async function busy(b,fn){b.disabled=true;try{await fn()}catch(e){toast(e.message,true)}finally{b.disabled=false}}
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b||b.closest('#reading, #setup, #service-controls, #service-panel, #task-chat, #editions, #edition-reader, #reissue, #morning')||b.type==='submit'&&b.form)return;const x=b.dataset;
 if(b.id==='sidebar-toggle')return;
 if(b.id==='workbench-nav'){setTaskNavOpen(taskNav.hidden);selectedTaskId='';sessionStorage.removeItem('paperdesk-task');return show('home');}
 if(x.projectAction==='rename'){renameProject(x.projectId,b);return}
 if(x.task){selectTask(x.task);return}
 if(x.taskAction){changeTask(x.taskAction,x.taskId,b);return}
 if(b.id==='new-task'){show('home');selectedTaskId='';sessionStorage.removeItem('paperdesk-task');form.elements.title.focus();return}
 if(b.id==='create-project'){
  const name=window.prompt('项目名称');
  if(name===null)return;
  return busy(b,async()=>{const r=await api('project/create',{name});await refresh(false,true);$('task-project').value=r.project.id;toast('项目已创建')});
 }
 if(x.page){if(x.page==='home'){selectedTaskId='';sessionStorage.removeItem('paperdesk-task');}return show(x.page)};
 if(x.reissue){
  rebuildDay.value=x.reissue;clearRebuild();$('reissue').scrollIntoView({block:'center'});$('reissue-preview').click();return;
 }
 if(x.thread)return busy(b,()=>taskChat.open(x.thread));
 if(x.refill)return busy(b,async()=>{
  const result=await api('task/refill',JSON.parse(x.refill));
  await refresh(false,true);toast(`已安排补读 ${result.queued} 篇，已通过的论文不会重读`);
 });
 if(x.reportDraft)return busy(b,async()=>{
  if(!window.confirm('将当前日报上传到微信公众号草稿箱，不会公开发表。是否继续？'))return;
  const r=await api('report/draft',{id:x.reportDraft});
  await refresh(false,true);
  toast(r.draft_id?'已创建微信公众号草稿':`已安排推送：${names[r.state]||r.state}`);
 });
 if(x.draft||x.preview||x.testPreview)return busy(b,()=>draftPreview({id:x.draft,preview:x.preview,testDraft:!!x.testPreview}));
 if(x.filter&&state){filter=x.filter;refillOnly=false;renderJobs(state.jobs);return}
 if(x.libraryPage){libraryPage+=x.libraryPage==='next'?1:-1;renderLibrary();$('list').focus();return}
  if(b.id==='today'){editionOrigin=b;return busy(b,()=>getEdition(state.now.slice(0,10),true))}
 if(b.closest('#wechat, #wx-preview'))return;if(x.kind)return select(x.kind);
 busy(b,async()=>{if(x.note)return article(x.note,b);if(x.issue||x.sample){
  const token=++articleSequence,r=await api('issue',{id:x.issue,sample:x.sample});
  if(token!==articleSequence)return;
  issueOrigin=b;display(r,x);return
 }
 if(x.retry){await api('retry',{id:x.retry});await refresh();toast('已安排续做')}if(b.id==='check'){await api('diagnose');await refresh();toast(state.health||'运行环境检查通过',!!state.health)}})
});
form.elements.pdfs.onchange=()=>{$('drop').querySelector('b').textContent=form.elements.pdfs.files.length?`已选择 ${form.elements.pdfs.files.length} 份文件`:'点击选择或拖入 PDF'};
form.onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{if(state.health){show('models');throw Error(state.health)}const f=form.elements;const data={kind,text:kind==='pdf'?'':f[kind].value.trim(),count:Number(f.count.value),share:f.share.checked,mode:state.settings.mode,title:f.title.value.trim(),project_id:f.project_id.value};
 if(kind==='pdf'){const list=[...f.pdfs.files];if(list.reduce((a,b)=>a+b.size,0)>30*1024*1024)throw Error('PDF 合计不能超过 30 MiB');data.files=await Promise.all(list.map(async file=>({name:file.name,data:await read(file)})))}
 const created=await api('submit',data);form.reset();f.pdfs.onchange();select(kind);await refresh();selectTask(created.id);toast('任务已加入精读队列')})};
$('config').onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{let data=Object.fromEntries(new FormData($('config')));Object.assign(data,{count:+data.count,daily:cfg.daily.checked,agree:cfg.agree.checked,scheduleOnly:true,revision:state.wechat.revision});await api('config',data);await refresh(true);toast('自动化设置已保存')})};
reportForm.oninput=reportForm.onchange=()=>{reportDirty=true;$('report-config-hint').textContent='有未保存的报告要求修改。';};
reportForm.onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{
 const data=reportData();
 if(!data.sections.length)throw Error('至少选择一个报告板块');
 const saved=await api('report-config',data);
 reportDirty=false;state.reportConfig=saved.reportConfig;loadReportConfig(saved.reportConfig);
 await refresh(false,true);$('report-config-hint').textContent='已保存。后续生成内容会使用这套要求，不会改写历史公众号草稿。';toast('报告要求已保存');
})};
$('report-reset').onclick=()=>{loadReportConfig(reportDefaults);reportDirty=true;$('report-config-hint').textContent='已恢复默认值，点击“保存报告要求”后才会生效。';};
morningForm.oninput=morningForm.onchange=()=>{morningDirty=true;$('morning-config-hint').textContent='有未保存的早报配置修改。';};
morningForm.onsubmit=e=>{e.preventDefault();$('morning-save').click()};
morningSection.addEventListener('click',e=>{
 const b=e.target.closest('button');if(!b)return;
 if(b.id==='morning-run'){
  if(!state||state.morning?.busy)return;
  b.disabled=true;
  (async()=>{try{await api('morning/run',{});await refresh(false,true);toast('已开始生成 AI 综合早报')}catch(err){toast(err.message,true)}finally{b.disabled=Boolean(state?.morning?.busy)}})();
  return;
 }
 if(b.id==='morning-save')return busy(b,async()=>{
  if(!morningForm.reportValidity())return;
  const saved=await api('morning/config',morningData());
  morningDirty=false;state.morning.config=saved.morning;loadMorning(saved.morning);
  await refresh(false,true);$('morning-config-hint').textContent='已保存。后续早报会使用这套配置。';toast('早报配置已保存');
 });
 if(b.id==='morning-latest')return busy(b,()=>draftPreview({morning:true}));
 if(b.dataset.morningPreview)return busy(b,()=>draftPreview({id:b.dataset.morningPreview,morning:true}));
 if(b.dataset.morningDownload)return busy(b,async()=>{
  const r=await api('morning/preview',{id:b.dataset.morningDownload});
  download(new Blob([morningHtmlDocument(r)],{type:'text/html;charset=utf-8'}),r.filename||`${r.day||'morning'}.html`);
  toast('早报 HTML 已下载');
 });
 const id=b.dataset.morningResubmit||b.dataset.morningRetry||b.dataset.morningPush;
 if(id){
  const path=b.dataset.morningResubmit?'morning/resubmit':b.dataset.morningRetry?'morning/retry':'morning/push';
  if(!confirmMorningDraft(path))return;
  return busy(b,()=>sendMorningDraft(path,id));
 }
});

const modelForm=$('setup'), mf=modelForm.elements;
let loadedModel=null, modelDirty=false, modelBusy=false;
function modelMessage(text,error=false){
 const box=$('model-message');box.hidden=!text;box.textContent=text;box.classList.toggle('error',error);
}
function keyHint(){
 const reuse=loadedModel?.hasKey&&loadedModel.gateway===mf.gateway.value.trim().replace(/\/+$/,'');
 mf.key.required=!reuse;
 mf.key.placeholder=reuse?'已配置，留空沿用原密钥':'请输入该网关的 API Key';
 $('key-note').textContent=(reuse?'仅更换密钥时需要填写。':'首次使用或更换网关后必须填写密钥。')+'密钥仅保存在本机，不在网页回显。';
 $('model-route').textContent='请填写基础地址，系统会自动追加 '+(mf.api.value==='chat'?'/chat/completions':'/responses')+'。';
}
function loadModel(m){
 loadedModel=m;modelDirty=false;modelMessage('');mf.key.value='';
 if(!m.editable)return;
 for(const k of ['gateway','model','api','callMinutes','minutes','usd','call','run','day'])mf[k].value=m[k]??'';
 keyHint();
}
function renderModel(s){
 const m=s.modelConfig, active=m.model|| (s.new?'尚未配置':'自定义智能体');
 $('active-model').textContent=active;$('settings-model').textContent=active;
 $('home-model').textContent=m.model?'模型：'+active+' ↗':'模型与 API ↗';
 $('setup').hidden=!m.editable;$('adapter-note').hidden=m.editable;
 if(!loadedModel||(!modelBusy&&!modelDirty&&loadedModel.revision!==m.revision))loadModel(m);
 const stale=loadedModel.revision!==m.revision, running=s.jobs.some(j=>j.state==='reading');
 $('model-status').textContent=stale?'配置已变更，请重新载入':running?'精读中，结束后可保存':modelDirty?'尚未保存':s.new?'待配置':m.editable?'已保存':'只读';
 $('model-status').classList.toggle('warn',stale||modelDirty||s.new);
 $('save-model').disabled=running||stale;$('probe-model').disabled=stale;
}
modelForm.oninput=()=>{modelDirty=true;modelMessage('');keyHint();renderModel(state)};
modelForm.addEventListener('invalid',e=>{if(e.target.closest('details'))$('model-limits').open=true},true);
function modelData(){
 const data=Object.fromEntries(new FormData(modelForm));data.revision=loadedModel.revision;
 for(const k of ['callMinutes','minutes','usd','call','run','day'])data[k]=data[k]===''?null:Number(data[k]);
 return data;
}
async function changeModel(test){
 if(modelBusy||!modelForm.reportValidity())return;
 const data=modelData();
 if(test&&!window.confirm('向 '+data.gateway+' 发送一次简短模型请求？可能产生费用，不会发送论文或自动保存。'))return;
 modelBusy=true;$('model-fields').disabled=true;modelMessage(test?'正在测试模型连接…':'正在检查本机配置…');
 try{
  if(test){
   await api('model-test',{...data,confirm:true});modelMessage('模型已返回有效响应。这不是完整的精读或工具调用测试。'+(modelDirty?'当前修改尚未保存。':''));
  }else{
   const saved=await api('model',data);loadModel(saved);state.modelConfig=saved;state.new=false;
   await refresh(false,true);modelMessage(state.health||'模型配置已保存，后续任务自动使用。',!!state.health);
  }
 }catch(e){modelMessage(e.message,true)}finally{modelBusy=false;$('model-fields').disabled=false;renderModel(state)}
}
modelForm.onsubmit=e=>{e.preventDefault();changeModel(false)};
$('probe-model').onclick=()=>changeModel(true);
$('reset-model').onclick=async()=>{await refresh(false,true);loadModel(state.modelConfig);renderModel(state)};
refresh();setInterval(()=>refresh(),6000);
