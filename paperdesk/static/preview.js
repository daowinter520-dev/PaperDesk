'use strict';

// Render the archived article, never a freshly parsed note. Keep the desk's
// typography out and only admit the static markup emitted by report.issue / SAMPLE.
function previewBody(html){
 const template=document.createElement('template');
 template.innerHTML=html;
 const allowed=new Set(['SECTION','P','H2','STRONG','IMG','A']);
 for(const el of template.content.querySelectorAll('*')){
  if(!allowed.has(el.tagName)){el.replaceWith(document.createTextNode(el.textContent));continue}
  const image=el.tagName==='IMG';
  const link=el.tagName==='A';
  if(image){
   if(!/^data:image\/png;base64,iVBORw0KGgo[A-Za-z0-9+/]*={0,2}$/.test(el.getAttribute('src')||'')){
    el.replaceWith(document.createTextNode(el.getAttribute('alt')||''));continue;
   }
  }
  if(link){
   const href=el.getAttribute('href')||'';
   try{
    const url=new URL(href,location.origin);
    if(!/^https?:$/.test(url.protocol)||!/^https?:\/\//i.test(href))throw Error('unsafe link');
    el.setAttribute('href',url.href);el.setAttribute('target','_blank');el.setAttribute('rel','noopener noreferrer');
   }catch(_){el.replaceWith(document.createTextNode(el.textContent));continue}
  }
  for(const key of el.getAttributeNames()){
   if(key!=='style'&&!(image&&['src','alt'].includes(key))&&!(link&&['href','target','rel'].includes(key)))el.removeAttribute(key);
  }
  for(const key of Array.from(el.style)){
   if(!['display','width','height','text-align','font-weight','letter-spacing','word-break','color','line-height','font-size','margin','margin-top','margin-bottom','margin-left','margin-right',
       'padding','padding-left','padding-right','padding-top','padding-bottom','background-color',
       'border-top','border-left','border-top-color','border-top-style','border-top-width',
       'border-left-color','border-left-style','border-left-width'].includes(key))el.style.removeProperty(key);
  }
 }
 return template.content;
}

function setupPreview(){
 const dialog=$('wx-preview'), image=$('pv-image'), save=$('pv-save'), push=$('pv-push'), missing=$('pv-missing');
 let opener=null;
 const root=$('pv-body').attachShadow({mode:'open'}), reset=document.createElement('style');
 reset.textContent=':host{display:block;color:#222;font-size:17px;line-height:1.6;letter-spacing:normal}*{box-sizing:border-box}p,h2{margin:0}h2{font-size:1.2em;line-height:1.4;font-weight:600}';
 root.addEventListener('click',event=>{
  if(event.defaultPrevented||event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  const path=typeof event.composedPath==='function'?event.composedPath():[event.target];
  const anchor=path.find(node=>node&&node.tagName==='A');
  if(!anchor)return;
  const href=anchor.getAttribute('href')||'';
  if(!/^https?:\/\//i.test(href))return;
  event.preventDefault();
  const opened=window.open(href,'_blank');
  if(opened){try{opened.opener=null}catch(_){}}
  else if(typeof toast==='function')toast('浏览器阻止了新窗口，请允许弹出窗口后重试。',true);
 });
 function card(active){
  dialog.classList.toggle('pv-show-card',active);
  $('pv-article').setAttribute('aria-pressed',String(!active));
  $('pv-message').setAttribute('aria-pressed',String(active));
 }
 $('pv-article').onclick=()=>card(false);
 $('pv-message').onclick=()=>card(true);
 $('pv-close').onclick=()=>dialog.close();
 dialog.onclose=()=>{
  image.removeAttribute('src');save.onclick=null;push.onclick=null;push.hidden=true;root.replaceChildren();$('pv-links').replaceChildren();
  opener?.focus({preventScroll:true});opener=null;
 };
 $('pv-top').onclick=()=>{card(false);$('pv-scroll').scrollTop=0};
 function outline(){
  const heads=root.querySelectorAll('section h2');
  $('pv-toc').hidden=heads.length<2;
  $('pv-links').replaceChildren();
  if(heads.length<2)return;
  for(const h of heads){
   const button=document.createElement('button'), n=document.createElement('span'), title=document.createElement('span');
   button.type='button';n.textContent=String($('pv-links').childElementCount+1).padStart(2,'0');
   title.textContent=h.textContent.replace(/^\d+　/,'');button.title=title.textContent;button.append(n,title);
   button.onclick=()=>{card(false);h.scrollIntoView({block:'start'})};
   $('pv-links').append(button);
  }
 }
 const widths=dialog.querySelectorAll('[data-width]');
 for(const b of widths)b.onclick=()=>{
  for(const item of widths)item.setAttribute('aria-pressed',String(item===b));
  dialog.style.setProperty('--phone-width',b.dataset.width+'px');
 };
 function noImage(message){
  image.hidden=save.hidden=true;missing.hidden=false;missing.textContent=message;
 }
 image.onerror=()=>noImage('封面无法显示');
 function renderMorningDelivery(r){
  const uncertain=r.state==='uncertain',writing=r.state==='writing';
  const path=r.draft_id?'morning/resubmit':r.canRetry?'morning/retry':'morning/push';
  const allowed=r.draft_id?r.canResubmit:r.canRetry||r.canPush;
  push.hidden=Boolean(r.empty);
  push.disabled=uncertain||writing||!r.wechatReady||r.empty||!allowed;
  const pending=uncertain?'待核对回执':writing?'正在投递':'';
  push.textContent=pending||(r.draft_id?'重新提交到草稿箱':!r.wechatReady?'请先配置公众号':r.canRetry?'重试推送':'推送到草稿箱');
  $('pv-state').textContent=pending||(r.empty?'暂无内容':!r.wechatReady?'请先配置公众号':r.draft_id?'已上传草稿':names[r.state]||r.state);
  $('pv-origin').textContent=r.draft_id&&!pending?'AI 早报 · 微信公众号草稿':'AI 早报 · 本地归档';
  async function deliver(){
   if(!confirmMorningDraft(path))return;
   push.disabled=true;
   try{
    const result=await sendMorningDraft(path,r.id);
    if(push.onclick===deliver)renderMorningDelivery({...result.report,wechatReady:r.wechatReady});
   }catch(e){if(push.onclick===deliver)push.disabled=false;toast(e.message,true)}
  }
  push.onclick=push.disabled?null:deliver;
 }
 let loading=false;
 return async function openPreview(query){
  if(loading||dialog.open)return;
  opener=document.activeElement;
  loading=true;
  try{
   const isMorning=Boolean(query.morning);
   const r=isMorning
    ? await api('morning/preview',{id:query.id||''})
    : await api('issue',{...query,wechat:true});
   if(isMorning){
    renderMorningDelivery(r);
   }else{
    const canPush=Boolean(query.id&&!query.preview&&!query.rebuild&&!query.testDraft&&!query.sample);
    push.hidden=!canPush;
    push.disabled=!canPush||r.state==='uncertain'||Boolean(r.draft_id);
    push.textContent=r.draft_id?'已上传草稿':'推送到草稿箱';
    push.onclick=canPush&&!r.draft_id?async()=>{
     if(!window.confirm('将当前日报上传到微信公众号草稿箱，不会公开发表。是否继续？'))return;
     push.disabled=true;
     try{
      const result=await api('report/draft',{id:query.id});
      await refresh(false,true);
      push.textContent=result.draft_id?'已上传草稿':'推送处理中';
      toast(result.draft_id?'已创建微信公众号草稿':`已安排推送：${names[result.state]||result.state}`);
     }catch(e){push.disabled=false;toast(e.message,true)}
    }:null;
    $('pv-state').textContent=(query.rebuild?'新版预览 · 尚未投递':query.testDraft?'测试稿':query.preview?'待编入本期':names[r.state]||r.state);
    $('pv-origin').textContent=(query.rebuild?`原版 ${r.rebuild.before} 篇 → 新版 ${r.rebuild.count} 篇 · ${r.rebuild.figures} 张原图。关闭预览后确认生成。`:query.testDraft?'测试示例 · 使用已保存的设置':query.preview?'截稿前预览 · 内容可能变化':'本期归档 · 本地快照');
   }
   $('pv-headline').textContent=$('pv-card-title').textContent=r.title;
   $('pv-byline').textContent=r.account;
   $('pv-date').textContent=r.day?r.day.replace(/^(\d+)-0?(\d+)-0?(\d+)$/,'$1年$2月$3日'):'';
   $('pv-digest').textContent=r.digest;
   $('pv-source').textContent=r.cover?(isMorning?'自动封面':r.fixed?'固定封面':'自动封面'):'';
   root.replaceChildren(reset,previewBody(r.html));outline();
   if(r.cover){
    missing.hidden=true;image.hidden=save.hidden=false;
    const mime='image/'+r.coverType;
    image.src='data:'+mime+';base64,'+r.cover;
    save.onclick=()=>{
     const blob=new Blob([Uint8Array.from(atob(r.cover),c=>c.charCodeAt(0))],{type:mime});
     const stem=isMorning?(r.filename||r.day||'morning').replace(/\.html$/i,''):(query.id||(query.testDraft?'test':r.day+'-preview'));
     download(blob,'PaperDesk-'+stem+(isMorning?'':(r.fixed?'-fixed':''))+'.'+r.coverType);
    };
   }else noImage(r.coverError||'暂无封面');
   card(false);dialog.showModal();$('pv-scroll').scrollTop=0;dialog.querySelector('.pv-side').scrollTop=0;
   return r;
  }finally{loading=false}
 };
}
