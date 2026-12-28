'use strict';
// Kept outside the queue DOM: a background refresh must never reset a draft.
function setupTaskChat(){
 const panel=$('task-chat'), log=$('tc-log'), form=$('tc-form'), text=$('tc-text'), input=$('tc-input'),
       count=$('tc-count'), answer=$('tc-answer'), send=$('tc-send'), error=$('tc-error');
 const drafts=new Map();
 const md=window.markdownit({html:false,linkify:false}).disable(['link','image','autolink']);
 let current=null, dirty=false, sending=false, sequence=0;
 const showError=msg=>{error.textContent=msg;error.hidden=!msg};
 function remember(){
  if(!current||!dirty)return;
  drafts.set(current.id,{version:current.version,source:current.source,query:input.value,count:count.value,
    question:current.questions[0]?.number,answer:answer.value,text:text.value});
 }
 function history(info){
  const follow=log.childElementCount===0||log.scrollHeight-log.scrollTop-log.clientHeight<=24;
  log.replaceChildren();
  for(const m of info.messages){
   const el=document.createElement('div'), caption=document.createElement('small'), bubble=document.createElement('div');
    el.className='tc-message '+(m.role==='response'?'model':m.role);
    caption.textContent=({user:'我',question:'我的追问',model:'精读助手',response:'精读助手',system:'研报台',progress:'执行进度'})[m.role]+'  '+m.at;
   if(m.role==='response')bubble.innerHTML=md.render(m.text);
   else bubble.textContent=m.text;
   el.append(caption,bubble);log.append(el);
  }
  if(follow)log.scrollTop=log.scrollHeight;
 }
 function display(info){
  current=info;dirty=false;showError('');
  const done=info.state==='done', running=info.state==='reading', queued=info.state==='queued',
        q=info.questions[0], src=info.source, topic=src?.kind==='topic', draft=drafts.get(info.id);
  $('tc-subtitle').textContent=(info.ask?'追问 · ':'')+names[info.state]+' · '+info.label;
  $('tc-source').hidden=input.disabled=!src;
  $('tc-limit').hidden=count.disabled=!topic;
  $('tc-kind').textContent=topic?'arXiv 检索式或英文主题':'论文链接、arXiv 编号或 DOI · 每行一个';
  input.maxLength=topic?300:32000;input.value=src?.text||'';count.value=src?.count||1;
  $('tc-question').hidden=answer.disabled=!q;
  $('tc-question-text').textContent=q?'精读助手提问：'+q.text:'';answer.value='';
  $('tc-label').textContent=done?'继续追问':running?'先写下想法（暂存于此页面）':info.ask?'本次追问的补充要求':'精读补充要求（可修改或清空）';
  text.placeholder=done?'例如：论文有哪些局限？请引用原文页码。':'例如：重点比较实验基线，核对表 2 的数据，注明页码。';
  text.required=done;text.value=done||running?'':info.instructions;
  if(draft){
   dirty=true;text.value=draft.text;
   if(q&&q.number===draft.question)answer.value=draft.answer;
   if(src&&draft.source&&draft.version===info.version){input.value=draft.query;count.value=draft.count}
   if(draft.version!==info.version)showError('任务已更新。已保留文字草稿，请核对当前状态与要求后再发送。');
  }
  const reason=info.errors.join(' · ')+' '+(info.messages.at(-1)?.text||'');
  const hint=done?'仅基于本任务已入库的论文回答，不修改原笔记或发送到微信。':
    running?'本轮正在执行，不打断当前模型。结束后可在这里发送草稿。':
    q?'回答后将交回原任务，已完成的论文不会重读。':
    info.refill?'只继续选中的补读论文，保留其他论文的进度。':
    info.state==='partial'?'续做会处理所有未完成论文。只想补读某一篇，请返回精读任务点击「补读此篇」。':
    topic?'请直接修改下方检索式，例如 cat:cs.IR。补充要求只用于精读，不影响检索。':
    src?'下载失败时请检查链接是否公开可访问。也可以直接改用 arXiv 编号。':
    /上限|预算|额度|限额/.test(reason)?'如已达到限额，请先在「模型与 API」调整限制或等待额度恢复。':
    '补充要求用于后续精读和核验。已完成的论文不会重读。';
  $('tc-hint').textContent=info.health||hint;
  $('tc-policy').textContent=(done||info.ask?'仅本地追问':'仅改本任务 · '+names[info.mode])+' · 调用模型可能收费';
  send.textContent=done?'发送追问':running?'执行中':q?'答复并续做':queued?'更新并排队':'发送并续做';
  send.disabled=running||sending;
  history(info);
 }
 async function open(id){
  const seq=++sequence, info=await api('task',{id});if(seq!==sequence)return;
  panel.showModal();display(info);panel.scrollTop=0;
 }
 async function sync(jobs){
  if(!panel.open||!current||sending)return;
  const j=jobs.find(x=>x.id===current.id);
  if(!j||j.state===current.state&&j.chatVersion===current.version)return;
  const seq=++sequence;
  try{
   const info=await api('task',{id:j.id});if(seq!==sequence||!panel.open)return;
   if(dirty&&current.state!=='reading'){
    remember();showError('任务已变化，当前输入仍在。请关闭后重新打开对话核对。');
    send.disabled=true;return;
   }
   remember();display(info);
  }catch(e){if(seq===sequence)showError(e.message)}
 }
 form.oninput=()=>{dirty=true};
 form.onsubmit=async e=>{
  e.preventDefault();if(sending||send.disabled)return;
  const {id,version,state,questions,source}=current;
  const data={id,version,state,instructions:text.value};
  if(source)data.source={kind:source.kind,text:input.value,count:+count.value};
  if(questions.length)Object.assign(data,{number:questions[0].number,answer:answer.value});
  sending=true;++sequence;send.disabled=true;$('tc-fields').disabled=true;showError('');
  try{
   const info=await api('task/send',data);
   drafts.delete(id);dirty=false;display(info);
   $('tc-hint').textContent=info.health||'已加入队列，进度和结果会在这里自动更新。';
   await refresh(false,true);
  }catch(e){showError(e.message)}finally{sending=false;$('tc-fields').disabled=false;send.disabled=current?.state==='reading'}
 };
 $('tc-close').onclick=()=>{if(!sending)panel.close()};
 panel.oncancel=e=>{if(sending)e.preventDefault()};
  panel.onclose=()=>{remember();current=null;++sequence};
 return {open,sync};
}
