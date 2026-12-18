'use strict';
const $=id=>document.getElementById(id), form=$('submit'), cfg=$('config').elements;
const icons={model:'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M2 9h3m-3 6h3m4 4v3m6-3v3m4-13h3m-3 6h3',home:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',book:'M3 4q4-2 9 1 5-3 9-1v16q-4-2-9 0-5-2-9 0z M12 5v15',file:'M5 3h10l4 4v14H5z M14 3v5h5 M8 12h8 M8 16h6',gear:'M3 7h4m4 0h10M3 17h10m4 0h4M11 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0M17 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0',arrow:'M4 12h16m-6-6 6 6-6 6',tray:'M3 13 7 4h10l4 9v7H3z M3 13h5l1 3h6l1-3h5'};
const svg=name=>`<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${icons[name]}"/></svg>`;
document.querySelectorAll('[data-icon]').forEach(i=>i.innerHTML=svg(i.dataset.icon));
$('waves').innerHTML=Array.from({length:19},(_,i)=>`<path d="M-10 ${31+i*4} Q58 ${9+i*3} 148 ${56+i*3} T355 ${15+i*5} V120H-10Z" fill="${i<9?'#d2e9da':'#e0eee5'}" stroke="${i<9?'#99c6b5':'#71afa1'}"/>`).join('');
const names={local:'仅本地',draft:'微信草稿',publish:'公开发表',queued:'等待精读',reading:'正在精读',paused:'已暂停',done:'已完成',failed:'未完成',pending:'待处理',published:'已发表',duplicate:'已读，跳过',downloaded:'已下载',ingested:'已入库',drafted:'已上传草稿',ready:'待投递',checking:'微信处理中',blocked:'微信已拒绝',uncertain:'待核对回执',rejected:'发表未通过',writing:'正在投递',limit_reached:'达到上限',waiting:'等待答复',stopped:'已叫停'};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const badge=s=>`<span class="badge ${['blocked','uncertain','rejected','failed','paused'].includes(s)?'warn':['queued','checking','reading'].includes(s)?'busy':''}">${esc(names[s]||s)}</span>`;
const empty=(title,info)=>`<div class="empty"><i>${svg('tray')}</i><b>${title}</b>${info}</div>`;
const btn=(a,v,t)=>`<button class="text" data-${a}="${esc(v)}">${t}</button>`;
let state,kind='links',timer,page='home',refreshing=false;
if(/^#[a-f0-9]{64}$/.test(location.hash)){sessionStorage.setItem('desk',location.hash.slice(1));history.replaceState(null,'','/')}
function toast(text,err=false){$('toast').hidden=false;$('toast').textContent=text;$('toast').className=err?'err':'';clearTimeout(timer);timer=setTimeout(()=>$('toast').hidden=true,5200)}
async function api(path,data={}){
 const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-Desk-Key':sessionStorage.getItem('desk')||''},body:JSON.stringify(data)});
 const v=await r.json();if(!r.ok)throw Error(v.error||'请求未完成');return v;
}
const read=f=>new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=()=>reject(Error('无法读取文件'));reader.readAsDataURL(f)});
function show(next){page=next;document.querySelectorAll('.screen').forEach(e=>e.hidden=e.id!==page);document.querySelectorAll('nav button').forEach(e=>e.classList.toggle('on',e.dataset.page===page));[$('heading').textContent,$('eyebrow').textContent]=({home:['论文工作台','RESEARCH DESK'],library:['论文库','LIBRARY'],reports:['每日简报','DAILY DIGEST'],models:['模型与 API','MODEL CONNECTION'],settings:['自动化设置','AUTOMATION']})[page];window.scrollTo(0,0)}
function select(k){kind=k;for(const el of document.querySelectorAll('[data-kind]')){el.classList.toggle('on',el.dataset.kind===k);$(el.dataset.kind).hidden=el.dataset.kind!==k}
 $('hint').textContent=({links:'最多 20 篇，自动跳过已读论文',pdf:'上传文件默认不投递到微信',topic:'按最新提交排序，建议使用英文'})[k];form.elements.share.checked=k!=='pdf';}
function account(){const m=cfg.mode.value;$('wechat').hidden=m==='local';$('agree').textContent=m==='publish'?'我确认拥有账号、封面和内容使用权限，已满足平台声明要求，授权系统无需逐篇确认即可公开发表。':'我确认有权使用该公众号、封面和内容，授权将所选摘要传到微信草稿箱。';cfg.agree.checked=false}
cfg.mode.onchange=account;
function init(s){for(const [key,val] of Object.entries(s.settings)){if(key==='daily')cfg[key].checked=val;else cfg[key].value=val}cfg.secret.placeholder=s.connected?'已保存，留空不修改':'填写公众号密钥';cfg.secret.value='';cfg.cover.value='';cfg.appid.readOnly=s.connected;account();select(kind)}
function books(list){return list.map(p=>`<div class="row book"><span class="tile">${svg('book')}</span><div class="info"><b>${esc(p.title)}</b><small>${esc([p.year,p.ref].filter(Boolean).join(' · '))}</small></div>${btn('sample',p.slug,'速览')}${btn('note',p.slug,'精读笔记')}</div>`).join('')}
function renderLibrary(){const q=$('search').value.trim().toLowerCase();$('list').innerHTML=books(state.library.filter(p=>[p.title,p.year,p.ref].join(' ').toLowerCase().includes(q)))||empty('暂无匹配论文','通过审查的笔记会自动出现在这里。')}
$('search').oninput=renderLibrary;
function render(s){
 const a=s.settings; $('schedule').textContent=a.daily?`每天 ${a.start} · ${a.topic} · 最多 ${a.count} 篇` : '每日自动检索未开启';$('clock').textContent=s.now+'　北京时间';$('health').textContent=s.health?'需要配置':'本地服务在线';$('dot').className=s.health?'':'ok';$('warning').hidden=!s.health&&!s.fault;$('warning').textContent=s.fault||s.health;$('env').textContent=s.health||'已连接 SIA。模型配置与 PDF 工具检查通过，未发起付费调用。';renderModel(s);$('test').hidden=a.mode==='local';$('cut').textContent=a.cut;$('mode').textContent=names[a.mode];$('nlib').textContent=s.library.length;$('num').textContent=Object.values(s.pending).reduce((x,y)=>x+y,0)+' 篇待编入';$('njob').textContent=s.jobs.length||'';$('sharebox').hidden=a.mode==='local';$('sharebox').querySelector('span').textContent='加入每日简报并'+(a.mode==='draft'?'上传到微信草稿箱':'在公众号公开发表');
 $('jobs').innerHTML=s.jobs.map(j=>`<div class="job"><div class="row"><div class="info"><b>${esc(j.label)}</b><small>${esc(j.created)} · ${esc(names[j.mode])}${j.scheduled?' · 定时检索':''}</small></div>${badge(j.state)}${['paused','failed'].includes(j.state)?btn('retry',j.id,'续做'):''}</div>${j.items.map(x=>`<div class="row muted"><div class="info">${esc(x.title)}${x.error?' · '+esc(x.error):''}</div>${x.note?btn('note',x.note,x.state==='duplicate'?'查看已有笔记':'查看笔记'):badge(x.state)}</div>`).join('')}${j.message?`<p>${esc(j.message)}</p>`:''}</div>`).join('')||empty('还没有精读任务','提交论文后，可以在这里查看进度和审查结果。');
 $('recent').innerHTML=s.library.length?`<article class="panel"><h2>最近精读</h2>${books(s.library.slice(0,3))}</article>`:'';renderLibrary();
 $('pending').innerHTML=Object.entries(s.pending).filter(([,n])=>n).map(([key,n])=>`<div class="row book"><b>${names[key]} · ${n} 篇${key!=='local'&&key!==a.mode?'（已暂停）':''}</b>${btn('preview',key,'预览本期')}</div>`).join('')||empty('还没有待编入的内容','历史论文不会自动投递。可前往论文库查看速览。');
 $('issues').innerHTML=s.reports.map(r=>`<div class="job"><div class="row"><div class="info"><b>${esc(r.title)}</b><small>${names[r.mode]}${r.publish_id?' · 发表任务 '+esc(r.publish_id):r.draft_id?' · 草稿 '+esc(r.draft_id):''}</small></div>${badge(r.state)}${btn('issue',r.id,'阅读全文')}${r.state==='blocked'?btn('retry',r.id,'重试'):''}</div>${r.error?`<p>${esc(r.error)}</p>`:''}${/^https:\/\/mp\.weixin\.qq\.com\//.test(r.url)?`<a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">查看微信原文</a>`:''}</div>`).join('')||empty('日报归档为空','首期日报生成后，将在这里显示投递回执。');
}
async function refresh(reset=false,force=false){if(refreshing&&!reset&&!force)return;refreshing=true;try{const s=await api('state');if(!state||reset||state.settings.mode!==s.settings.mode)init(s);if(!state&&s.new)show('models');state=s;render(s)}catch(e){$('warning').hidden=false;$('warning').textContent=e.message;$('health').textContent='未连接';$('dot').className=''}finally{refreshing=false}}
function display(title,html){$('rt').textContent=title;$('content').innerHTML=html;$('reader').showModal();$('reader').scrollTop=0}
function download(blob,name){
 const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),60000);
}
async function article(slug){
 const r=await api('note',{slug}),root=$('reading'),view=Reading.render(r,window);
 root.innerHTML=view.html;root.showModal();root.scrollTop=0;
 root.querySelector('[data-op=theme]').textContent=root.classList.contains('night')?'日间':'夜间';
 const save=root.querySelector('[data-op=save]'),print=root.querySelector('[data-op=print]');
 print.disabled=save.disabled=true;
 const files=view.images.map(async(name,i)=>{
  const img=root.querySelector('[data-asset="'+i+'"]');
  try{const {data}=await api('asset',{slug,name});img.src='data:image/'+name.split('.').pop().toLowerCase().replace('jpg','jpeg')+';base64,'+data;await img.decode()}
  catch{img.parentElement.replaceWith('图片暂不可用，请查看原文。')}
 });
 const snapshot=async()=>{
  const css=await Promise.all(['/reader.css','/katex.min.css'].map(async path=>{const res=await fetch(path);if(!res.ok)throw Error('无法读取样式');return res.text()}));
  const copy=root.cloneNode(true);copy.querySelector('.lightbox img').removeAttribute('src');
  copy.querySelectorAll('[disabled]').forEach(b=>b.disabled=false);
  download(new Blob([Reading.portable(copy.innerHTML,css.join('\n'),r.title)],{type:'text/html;charset=utf-8'}),slug+'-精读.html');
 };
 Reading.boot(root,{close:()=>root.close(),save:()=>busy(save,snapshot),pdf:async()=>{
  try{const {data}=await api('original',{slug});download(new Blob([Uint8Array.from(atob(data),ch=>ch.charCodeAt(0))],{type:'application/pdf'}),slug+'.pdf')}
  catch(e){window.alert(e.message)}
 }});
 await Promise.all(files);save.disabled=print.disabled=false;
}
$('close').onclick=()=>$('reader').close();
async function busy(b,fn){b.disabled=true;try{await fn()}catch(e){toast(e.message,true)}finally{b.disabled=false}}
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b||b.closest('#reading, #setup')||b.type==='submit'&&b.form)return;const x=b.dataset;
 if(x.page)return show(x.page);if(x.kind)return select(x.kind);
 busy(b,async()=>{if(x.note)return article(x.note);if(x.issue||x.sample||x.preview){const r=await api('issue',{id:x.issue,sample:x.sample,preview:x.preview});display(x.sample?'日报样式预览 · 不会投递':r.title,r.html);return}
 if(x.retry){await api('retry',{id:x.retry});await refresh();toast('已安排续做')}if(b.id==='check'){await api('diagnose');await refresh();toast(state.health||'运行环境检查通过',!!state.health)}if(b.id==='test'){await api('test');toast('凭据验证成功，未上传内容。发表权限需以真实回执为准。')}})
});
form.elements.pdfs.onchange=()=>{$('drop').querySelector('b').textContent=form.elements.pdfs.files.length?`已选择 ${form.elements.pdfs.files.length} 份文件`:'点击选择或拖入 PDF'};
form.onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{if(state.health){show('models');throw Error(state.health)}const f=form.elements;const data={kind,text:kind==='pdf'?'':f[kind].value.trim(),count:Number(f.count.value),share:f.share.checked,mode:state.settings.mode};
 if(kind==='pdf'){const list=[...f.pdfs.files];if(list.reduce((a,b)=>a+b.size,0)>30*1024*1024)throw Error('PDF 合计不能超过 30 MiB');data.files=await Promise.all(list.map(async file=>({name:file.name,data:await read(file)})))}
 await api('submit',data);form.reset();f.pdfs.onchange();select(kind);await refresh();toast('任务已加入精读队列')})};
$('config').onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{let data=Object.fromEntries(new FormData($('config')));const cover=cfg.cover.files[0];if(cover&&cover.size>2097152)throw Error('封面请控制在 2 MiB 以内');Object.assign(data,{count:+data.count,daily:cfg.daily.checked,agree:cfg.agree.checked,cover:cover?await read(cover):''});await api('config',data);await refresh(true);toast('自动化设置已保存')})};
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
 for(const k of ['gateway','model','api','minutes','usd','call','run','day'])mf[k].value=m[k]??'';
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
 for(const k of ['minutes','usd','call','run','day'])data[k]=data[k]===''?null:Number(data[k]);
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
