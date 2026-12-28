'use strict';
// Runs both in a sandboxed workbench preview and in the standalone file.
(() => {
 const notes=JSON.parse(document.getElementById('notes').textContent);
 const articles=[...document.querySelectorAll('article')], rows=[...document.querySelectorAll('tbody tr')];
 const navLinks=[...document.querySelectorAll('nav a')];
 const search=document.getElementById('filter'), all=document.getElementById('all'), zoom=document.getElementById('zoom');
 const texts=articles.map((a,i)=>(a.textContent+' '+notes[i].text).toLowerCase());
 const details=articles.map(a=>a.querySelector('details'));
 function sync(){
  const visible=details.filter((d,i)=>!articles[i].hidden);
  all.disabled=!visible.length;
  all.textContent=visible.length&&visible.every(d=>d.open)?'收起全部':'展开全部';
  document.getElementById('matches').textContent=visible.length+' / '+notes.length+' 篇';
  document.getElementById('empty').hidden=!!visible.length;
  document.getElementById('compare').hidden=!visible.length;
  const jump=document.querySelector('.jump');
  if(jump)jump.hidden=!visible.length;
 }
 function filter(){
  const q=search.value.trim().toLowerCase();
  articles.forEach((a,i)=>{
   const visible=texts[i].includes(q);
   a.hidden=rows[i].hidden=!visible;
   if(navLinks[i])navLinks[i].hidden=!visible;
  });sync();
 }
 search.oninput=filter;
 // Fragment navigation in srcdoc would otherwise resolve against the workbench URL.
 document.addEventListener('click',e=>{
  const link=e.target.closest('a[href^="#"]');
  if(!link)return;
  const dest=document.getElementById(link.getAttribute('href').slice(1));
  if(dest){e.preventDefault();dest.scrollIntoView()}
 });
 all.onclick=()=>{
  const open=all.textContent==='展开全部';
  details.forEach((d,i)=>{if(!articles[i].hidden)d.open=open});sync();
 };
 function render(d,i){
  const root=d.querySelector('.note'), note=notes[i];
  if(root.hasChildNodes())return;
  try{
   const result=Reading.render(note,{markdownit,katex});
   root.innerHTML=result.body;
   root.querySelectorAll('h2[id]').forEach(h=>h.id=note.slug+'-'+h.id);
   root.querySelectorAll('.local-original').forEach(a=>a.replaceWith('本地 PDF（仅在论文库可用）'));
   root.querySelectorAll('[data-asset]').forEach(img=>{
    const url=note.assets[result.images[+img.dataset.asset]], b=img.closest('button');
    if(!url){b.replaceWith('插图未收录，请参阅原文。');return}
    img.src=url;
    b.onclick=()=>{const big=zoom.querySelector('img');big.src=url;big.alt=img.alt;zoom.showModal()};
   });
  }catch{root.textContent=note.text;root.style.whiteSpace='pre-wrap'}
 }
 zoom.onclick=()=>zoom.close();
 details.forEach((d,i)=>d.ontoggle=()=>{if(d.open)render(d,i);sync()});
 for(const el of document.querySelectorAll('.math')){
  if(!el.textContent.includes('$'))continue;
  const parts=el.textContent.split(/(\$[^$\n]+\$)/g);
  el.replaceChildren();
  parts.forEach((part,i)=>{
   if(i%2===0){el.append(part);return}
   const span=document.createElement('span');
   try{katex.render(part.slice(1,-1),span,{trust:false,maxSize:15,maxExpand:900,strict:'ignore'});el.append(span)}
   catch{el.append(part)}
  });
 }
 filter();
})();
