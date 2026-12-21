'use strict';
// The same renderer builds the local reader and portable, pre-rendered HTML.
const Reading = (() => {
 function render(r, libs) {
  const {markdownit,katex,hljs}=libs;
  const md=markdownit({html:false,linkify:false,highlight:(src,lang)=>{
   if(hljs && /^[\w+-]+$/.test(lang) && hljs.getLanguage(lang) && src.length<60000)
    return hljs.highlight(src,{language:lang,ignoreIllegals:true}).value;
   return '';
  }});
  const escape=md.utils.escapeHtml, toc=[], images=[];
  const formula=(src,displayMode)=>{
   try{return katex.renderToString(src,{displayMode,trust:false,maxSize:15,maxExpand:900,strict:'ignore'})}
   catch{return '<code>'+escape(src)+'</code>'}
  };
  md.inline.ruler.before('escape','tex',(s,silent)=>{
   if(s.src[s.pos]!=='$')return false;
   const sep=s.src.startsWith('$$',s.pos)?'$$':'$', start=s.pos+sep.length;
   let end=s.src.indexOf(sep,start);
   while(end>0&&s.src[end-1]==='\\')end=s.src.indexOf(sep,end+sep.length);
   if(end<=start||end+sep.length>s.posMax||s.src.slice(start,end).includes('\n'))return false;
   if(!silent){const t=s.push('tex','math',0);t.content=s.src.slice(start,end);t.block=sep==='$$'}
   s.pos=end+sep.length;return true;
  });
  md.block.ruler.before('fence','texblock',(s,line,end,silent)=>{
   const row=i=>s.src.slice(s.bMarks[i]+s.tShift[i],s.eMarks[i]).trim();
   if(!row(line).startsWith('$$'))return false;
   let last=line;
   if(!row(line).slice(2).endsWith('$$')){last++;while(last<end&&!row(last).endsWith('$$'))last++}
   if(last===end)return false;
   if(!silent){const t=s.push('tex','math',0);t.block=true;t.content=s.getLines(line,last+1,s.blkIndent,false).trim().slice(2,-2).trim();s.line=last+1}
   return true;
  },{alt:['paragraph']});
  md.renderer.rules.tex=(ts,i)=>ts[i].block?'<span class="equation">'+formula(ts[i].content,true)+'</span>':formula(ts[i].content,false);
  md.renderer.rules.link_open=(ts,i)=>{
   const u=ts[i].attrGet('href')||'';
   if(u.replace(/#page=[1-9]\d{0,4}$/,'')===`../originals/${r.slug}.pdf`)return '<a class="local-original" href="#local-pdf">';
   return /^https?:\/\//i.test(u)?`<a href="${escape(u)}" target="_blank" rel="noopener noreferrer">`:'<a>';
  };
  md.renderer.rules.image=(ts,i)=>{
   const t=ts[i], src=t.attrGet('src')||'', name=src.split('/').pop(), alt=escape(t.content);
   if(src!==`../assets/${r.slug}/${name}`||!/^[-\w.]+\.(png|jpe?g|webp)$/i.test(name))return alt;
   const index=images.push(name)-1, p=name.match(/-p(\d+)-/)||t.content.match(/(?:第\s*|p\.\s*)(\d+)/i);
   const pdf=r.links?.['PDF 全文'];
   const anchor=p&&/^https?:\/\//i.test(pdf||'')?`　<a href="${escape(pdf)}#page=${p[1]}" target="_blank" rel="noreferrer">查看原页 ↗</a>`:'';
   return `<span class="illustration"><button type="button" data-zoom aria-label="放大图片"><img data-asset="${index}" alt="${alt}"></button><span>${alt}${anchor}</span></span>`;
  };
  const tokens=md.parse(r.text.replace(/^\uFEFF?---\r?\n[\s\S]*?\n---\r?\n/,''),{});
  for(let i=0;i<tokens.length;i++){
   const t=tokens[i],next=tokens[i+1];
   // Only visualize comparable, explicitly bounded two-column metrics. Keep all numeric cells.
   if(t.type==='table_open'){
    const rows=[];
    for(let j=i+1;j<tokens.length&&tokens[j].type!=='table_close';j++){
     if(tokens[j].type==='tr_open')rows.push([]);
     if(tokens[j].type==='inline')rows.at(-1).push([tokens[j-1],tokens[j].content.replace(/\*\*/g,'').trim()]);
    }
    for(const row of rows.slice(1))for(const [cell,value] of row){
     if(/^[-+−]?\d+(?:[.,]\d+)*(?:\s*±\s*\d+(?:\.\d+)?)?%?$/.test(value)&&!cell.attrGet('style'))cell.attrSet('class','numeric');
    }
    if(rows.length>2&&rows.every(row=>row.length===2)&&/EM\b|准确率|召回率|Accuracy|F1|%/i.test(rows[0][1][1])){
     const cells=rows.slice(1).map(row=>row[1]);
     if(cells.every(([,v])=>/^\d+(?:\.\d+)?%?$/.test(v)&&parseFloat(v)<=100)&&cells.some(([,v])=>parseFloat(v)>1)){
      for(const [cell,value] of cells){cell.attrSet('class','metric');cell.attrSet('style','--value:'+parseFloat(value)+'%')}
     }
    }
   }
   if(t.type==='heading_open' && t.tag==='h2'){
    const id='part-'+toc.length;
    toc.push(`<a href="#${id}"><span>${String(toc.length+1).padStart(2,'0')}</span>${escape(next.content)}</a>`);
    t.attrSet('id',id);
    if(/局限|不足/.test(next.content))t.attrSet('class','limits');
    if(/一句话|摘要/.test(next.content)&&tokens[i+3]?.type==='paragraph_open')tokens[i+3].attrSet('class','key-point');
   }
   if(t.type==='blockquote_open'){
    const first=tokens[i+2]?.children?.[0];
    const call=first?.type==='text'&&first.content.match(/^\[!(abstract|tip|warning|info|question|success|example|note)\][+-]?\s*(.*)$/i);
    if(call){t.attrSet('class','callout '+call[1].toLowerCase());first.content=call[2]||call[1];first.type='calltitle'}
   }
  }
  md.renderer.rules.calltitle=(ts,i)=>`<b>${escape(ts[i].content)}</b>`;
  const body=md.renderer.render(tokens,md.options,{});
  const refs=Object.entries(r.links||{}).filter(([,u])=>/^https?:\/\//i.test(u)).map(([label,u])=>`<a href="${escape(u)}" target="_blank" rel="noreferrer">${escape(label)} ↗</a>`).join('');
  return {images,body,html:`<div class="readbar"><b>SIA　/　论文精读</b>${refs}
   <select aria-label="阅读布局" data-layout><option value="normal">标准</option><option value="focus">专注</option><option value="wide">宽读</option></select>
   <button data-op="minus" aria-label="减小字号">A−</button><button data-op="plus" aria-label="增大字号">A+</button><button data-op="theme">夜间</button><button data-op="print">打印</button><button data-op="save">导出 HTML</button><button data-op="close" aria-label="关闭精读">×</button>
   <select aria-label="本篇目录" data-chapters></select><div class="readprogress"></div></div>
   <div class="pagespread"><div class="outline"><small>本篇目录</small>${toc.join('')}</div><article class="manuscript"><div class="folio">RESEARCH NOTES　 /　 ${escape(String(r.year||'SIA'))}</div>${body}<footer>论文精读　 /　 SIA</footer></article></div><dialog class="lightbox"><button aria-label="关闭图片">关闭 ×</button><img alt=""></dialog>`};
 }
 function boot(root,actions={}){
  const find=q=>root.querySelector(q), list=q=>[...root.querySelectorAll(q)];
  const heads=list('.manuscript h2[id]'), toc=list('.outline a'), light=find('.lightbox');
  const layout=find('[data-layout]'), chapters=find('[data-chapters]');
  layout.value=root.dataset.layout||'normal';
  layout.onchange=()=>{
   const at=heads[chapters.selectedIndex], top=at?.getBoundingClientRect().top;
   root.dataset.layout=layout.value;
   if(at&&root.scrollTop>0)root.scrollTop+=at.getBoundingClientRect().top-top;
   progress();
  };
  chapters.replaceChildren(...heads.map((h,i)=>new Option(`${i+1} · ${h.textContent}`,String(i))));
  chapters.hidden=!heads.length;
  chapters.onchange=()=>heads[chapters.selectedIndex]?.scrollIntoView({block:'start'});
  let zoomTrigger=null;
  let size=parseInt(root.style.getPropertyValue('--read-size'),10)||18;
  function progress(){
   const end=root.scrollHeight-root.clientHeight;
   find('.readprogress').style.width=(end>0?Math.min(100,root.scrollTop/end*100):100)+'%';
   let n=0;
   heads.forEach((h,i)=>{if(h.getBoundingClientRect().top<root.clientHeight*.3)n=i});
   if(root.scrollTop>=end-2)n=heads.length-1;
   if(heads.length&&chapters.selectedIndex!==n)chapters.selectedIndex=n;
   toc.forEach((link,i)=>link.classList.toggle('reading',i===n));
  }
  toc.forEach((a,i)=>a.onclick=e=>{e.preventDefault();heads[i].scrollIntoView({block:'start'})});
  list('[data-zoom]').forEach(b=>b.onclick=()=>{const im=b.querySelector('img');if(!im?.src)return;zoomTrigger=b;const big=light.querySelector('img');big.src=im.src;big.alt=im.alt;light.showModal()});
  light.onclick=()=>light.close();
  light.onclose=()=>{zoomTrigger?.focus();zoomTrigger=null};
  list('.local-original').forEach(a=>a.onclick=e=>{e.preventDefault();actions.pdf?.()});
  const ops={minus:()=>scale(-1),plus:()=>scale(1),theme:()=>{find('[data-op=theme]').textContent=root.classList.toggle('night')?'日间':'夜间'},print:()=>window.print(),...actions};
  function scale(delta){size=Math.max(14,Math.min(24,size+delta));root.style.setProperty('--read-size',size+'px');progress()}
  list('[data-op]').forEach(b=>{b.onclick=ops[b.dataset.op]});
  // The workbench reuses the same dialog for every paper.
  root.oncancel=actions.close?e=>{e.preventDefault();actions.close()}:null;
  root.onscroll=()=>{progress();actions.scroll?.(root.scrollTop)};
  list('img').forEach(im=>im.onload=progress);progress();
 }
 function portable(html,css,title){
  const safe=title.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
  html=html.replace(/(<button data-op="theme"[^>]*>)日间/, '$1夜间');
  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>${safe}</title><style>${css}</style></head><body style="margin:0"><div id="reading">${html.replace(/<button data-op="(?:save|close)"[^>]*>[^<]*<\/button>/g,'').replace(/<a class="local-original"[^>]*>[^<]*<\/a>/g,'本地 PDF（仅在原知识库可用）')}</div><script>(${boot.toString()})(document.getElementById('reading'))<\/script></body></html>`;
 }
 return {render,boot,portable};
})();
if(typeof module!=='undefined')module.exports=Reading;
