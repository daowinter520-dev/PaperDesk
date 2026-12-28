'use strict';
function setupWechat(){
 const form=$('wx-form'), f=form.elements;
 let revision='',dirty=false,pending='',reload=false;
 const text=(id,value)=>$(id).textContent=value;
 function load(s){
  const w=s.wechat;
  revision=w.revision;dirty=false;reload=false;
  f.account_name.value=w.account_name;f.network.value=w.network;
  f.appid.value=s.settings.appid;f.appid.readOnly=w.bound;
  f.secret.value='';f.secret.required=!w.hasSecret;
  f.secret.placeholder=w.hasSecret?'已保存，留空不修改':'填写公众号密钥';
  f.cover.value='';f.cover_mode.value=w.cover_mode;f.mode.value=s.settings.mode;f.agree.checked=false;
  $('wx-error').hidden=true;
 }
 function controls(s){
  const w=s.wechat, busy=!!pending||w.busy, mode=f.mode.value;
  const stale=revision!==w.revision, changed=dirty||stale;
  $('wx-fields').disabled=busy;
  f.secret.required=!w.hasSecret||f.appid.value!==s.settings.appid;
  $('wx-saved').className='badge'+(changed?' warn':'');
  text('wx-saved',stale?'配置已变化，请重新载入':dirty?'尚未保存':w.bound?'已绑定':w.hasSecret?'已保存 · 待验证':'未配置');
  const auto=f.cover_mode.value==='auto';
  $('wx-fixed').hidden=$('wx-cover').hidden=auto;
  text('wx-cover-mode',auto?'本地生成 1410 × 600 PNG。授权投递后，每期上传一张永久素材。':'新一期投递时使用固定图，仍可在简报里下载自动生成的图。');
  text('wx-cover',f.cover.files.length?'保存后将使用新封面。':w.hasCover?'已有固定封面，留空不修改。':'请选择有权使用的封面。');
  $('wx-consent').hidden=mode==='local';f.agree.required=mode!=='local';
  text('wx-agree',mode==='publish'?'我确认有权使用账号、封面、论文原图和文字内容，已满足平台声明要求，授权无需逐篇确认即可公开发表。':'我确认有权使用账号、封面、论文原图和文字内容，授权将所选日报上传至微信草稿箱。');
  text('wx-hint',mode==='local'?'不自动上传。已提交的发表无法撤回。':'所选论文和每日检索结果将连同正文原图、封面一起投递，请确认使用授权。恢复原模式会继续对应队列。公开发表不等于群发。');
  $('wx-probe').disabled=busy||changed||!w.hasSecret;
  text('wx-probe',pending==='probe'?'检查中…':'检查连接');
  const ready=changed?'请先保存设置，再检查连接。':!w.probe?.ok?'请先通过连接检查。':'';
  $('wx-draft').disabled=busy||!!ready;
  text('wx-ready',ready);text('wx-draft',pending==='draft'?'正在发送…':'发送测试草稿');
 }
 function diagnostics(w){
  const p=w.probe,t=w.test, denied=p?.code===40164, refused=t?.state==='blocked';
  const list=[['微信网络',p?.ok||p?.code?'已连通':p?'未确认':'待检查'],
   ['账号凭据',p?.ok?'已验证':[40001,40013,40125].includes(p?.code)?'请核对':'待验证'],
   ['IP 白名单',denied?'需设置':p?.ok?'本次通过':'待验证'],
   ['封面素材',refused&&t.operation==='cover'?'上传被拒':w.media?'曾上传成功':'未验证'],
   ['草稿箱',refused&&t.operation==='draft'?'创建被拒':w.drafted?'曾创建成功':'未验证'],
   ['公开发表',w.published?'曾发表成功':'未验证']];
  $('wx-status').innerHTML=list.map(([name,status])=>`<div class="row"><span>${name}</span><span class="badge ${/已|成功|通过/.test(status)?'':/拒|核对|设置/.test(status)?'warn':'wx-neutral'}">${status}</span></div>`).join('');
  const info=p?`${p.time} · ${p.message}`:w.hasSecret?'点击「检查连接」验证已保存的账号。':'先保存 AppID 和 AppSecret，可保持仅本地模式。';
  text('wx-feedback',pending==='probe'?'正在请求微信令牌…':info);
  $('wx-feedback').classList.toggle('problem',!!p&&!p.ok);
  $('wx-whitelist').hidden=!denied;$('wx-ip-row').hidden=!p?.ip;text('wx-ip',p?.ip||'');
  text('wx-guide',p?.ip?'确认上方微信返回的 IP 属于你的可信出口后再添加，保留原有名单。':'微信没有返回可确认的公网 IP，请检查直连或代理设置，勿猜测地址。');
  $('wx-receipt').hidden=!t;
  if(t){
   text('wx-receipt',`${t.time} · ${t.operation==='cover'?'封面':'草稿'}：${t.message}`);
   $('wx-receipt').classList.toggle('problem',t.state==='blocked'||t.state==='uncertain');
  }
 }
 function render(s){
  const w=s.wechat,a=s.settings;
  if(reload||(!dirty&&revision!==w.revision))load(s);
  if(w.bound&&!dirty)f.appid.readOnly=true;
  controls(s);diagnostics(w);
  text('wx-plan',`${a.daily?'每天 '+a.start+' 检索':'每日检索未开启'} · ${a.cut} 截稿 · ${names[a.mode]}`);
 }
 form.oninput=e=>{dirty=true;if(e.target!==f.agree)f.agree.checked=false;controls(state)};
 function error(message){text('wx-error',message);$('wx-error').hidden=false;toast(message,true)}
 async function request(op,data){
  if(pending)return;
  pending=op;$('wx-error').hidden=true;render(state);
  try{
   if(op==='config'&&f.cover_mode.value==='fixed'&&f.cover.files.length){
    const file=f.cover.files[0];if(file.size>2097152)throw Error('封面请控制在 2 MiB 以内');
    data.cover=await read(file);
   }
   const r=await api('wechat/'+op,data);
   if(op==='config'){f.secret.value='';reload=true;toast('公众号设置已保存')}
   else toast(r.message,!(r.ok||r.state==='drafted'));
  }catch(e){error(op==='draft'?e.message+'。若未收到回执，请先核对微信后台，不要重复发送。':e.message)}
  finally{await refresh(false,true);pending='';render(state)}
 }
 form.onsubmit=e=>{
  e.preventDefault();
  const mode=f.mode.value;
  if(revision!==state.wechat.revision)return error('其他窗口已修改设置，请重新载入。');
  if(mode==='publish'&&!confirm('授权自动公开发表？投递范围内的日报将无需逐篇确认即可对外公开，恢复此模式还会继续原公开队列。'))return;
  request('config',{revision,mode,cover_mode:f.cover_mode.value,network:f.network.value,account_name:f.account_name.value,
   appid:f.appid.value,secret:f.secret.value,agree:f.agree.checked,publishConfirm:mode==='publish'&&f.agree.checked});
 };
 $('wx-reset').onclick=async()=>{if(dirty&&!confirm('放弃尚未保存的公众号设置？'))return;reload=true;await refresh(false,true)};
 $('wx-probe').onclick=()=>request('probe',{revision});
 $('wx-copy').onclick=async()=>{
  try{await navigator.clipboard.writeText($('wx-ip').textContent);toast('已复制微信返回的 IP')}
  catch{toast('浏览器未允许复制，请选中地址手动复制。',true)}
 };
 $('wx-draft').onclick=()=>{
  const w=state.wechat, uncertain=w.test?.state==='uncertain';
  if(uncertain&&!confirm('上次写入结果未知。已核对公众号永久素材和草稿箱，仍需创建一篇新草稿？'))return;
  if(!confirm(`向 ${state.settings.appid} 的真实草稿箱发送一篇固定示例？\n可能上传一张永久封面素材。不调用模型、不发表、不群发。`))return;
  request('draft',{revision,ticket:w.ticket,confirm:true,reconciled:uncertain});
 };
 return {render};
}
