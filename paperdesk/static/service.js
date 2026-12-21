'use strict';
function setupService(invalidateRefresh){
 const panel=$('service-panel'), title=$('service-title'), info=$('service-info'), note=$('service-note');
 const cancel=$('service-cancel'), confirm=$('service-confirm'), error=$('service-error');
 const buttons=document.querySelectorAll('[data-service]');
 let current, target, op, paused=false;
 function status(text,ready=false){
  $('health').textContent=text;
  $('dot').className=ready?'ok':'';
  for(const button of buttons)button.disabled=!ready;
 }
 function startHint(){
  if(target.lima)return '双击 PaperDesk.command 恢复运行。Lima 虚拟机仍在运行，如需一并停止，请双击 Stop.command。';
  return 'Windows 双击 PaperDesk.cmd 恢复运行；Linux 请重新启动研报台。';
 }
 for(const button of buttons)button.onclick=()=>{
  if(!current||paused)return;
  target=current;
  op=button.dataset.service;
  const stopping=op==='stop';
  title.textContent=stopping?'关闭研报台服务？':'重启研报台服务？';
  info.textContent='每日检索、论文精读和微信投递将暂停。'+(stopping?'重新启动后才会继续。若只想离开，关掉浏览器标签页即可。':'服务就绪后，本页会自动刷新。请先保存未提交的修改。');
  note.textContent='已保存的设置、笔记、草稿和排队任务都会保留。若有任务正在执行，本次操作会被拒绝。'+(stopping&&target.lima?'本次只关闭服务，保留 Lima 运行。':'');
  error.hidden=true;
  confirm.textContent=stopping?'确认关闭':'确认重启';
  confirm.classList.toggle('stop',stopping);
  panel.showModal();cancel.focus();
 };
 cancel.onclick=()=>panel.close();
 panel.oncancel=e=>{if(paused)e.preventDefault()};
 async function checkTransition(){
  // Probe only the public instance header, never resend a write or a private key.
  let misses=0;
  const deadline=Date.now()+20000;
  while(Date.now()<deadline){
   await new Promise(resolve=>setTimeout(resolve,450));
   const controller=new AbortController(), timeout=setTimeout(()=>controller.abort(),1500);
   try{
    const res=await fetch('/',{signal:controller.signal,cache:'no-store',redirect:'error'});
    const id=res.headers.get('X-PaperDesk-Instance');
    if(res.ok&&/^[0-9a-f]{32}$/.test(id)&&id!==target.instance){location.reload();return}
    misses=0;
   }catch(e){
    if(op==='stop'&&++misses>=2){
     title.textContent='服务已关闭';status('服务已关闭');
     info.textContent='现在可以关闭此页。重新启动前，每日检索、精读和微信投递已暂停。';
     note.textContent=startHint();return;
    }
   }finally{clearTimeout(timeout)}
  }
  title.textContent='尚未确认服务状态';status('未连接');
  info.textContent='请检查服务是否已启动。不会重复发送操作。';note.textContent=startHint();
 }
 confirm.onclick=async()=>{
  if(paused)return;
  paused=true;invalidateRefresh();
  cancel.disabled=confirm.disabled=true;error.hidden=true;
  try{
   const ack=await api('service',{op,instance:target.instance,confirm:true});
   if(ack.accepted!==op)throw Error('服务未确认，请重新打开工作台。');
  }catch(e){
   paused=false;cancel.disabled=confirm.disabled=false;
   error.textContent=e instanceof TypeError?'未收到回复，请检查服务状态。':e.message;
   error.hidden=false;cancel.focus();refresh();return;
  }
  title.textContent=op==='stop'?'正在关闭服务…':'正在重启服务…';status(title.textContent);
  info.textContent='正在确认本机服务状态，请稍候。';note.textContent='此页面不会重复提交任务。';
  cancel.hidden=confirm.hidden=true;
  await checkTransition();
 };
 return {paused:()=>paused,online(service){current=service;status(service?'后台服务在线':'请更新服务',!!service)},
         offline(){current=null;status('未连接')}};
}
