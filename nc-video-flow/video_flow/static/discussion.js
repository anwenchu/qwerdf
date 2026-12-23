// Messages belong to one project. Only the current draft can be adopted.
function scriptSource(p){
 return pendingScript(p)||(p.scripts||[]).find(s=>s.id===p.script_id);
}

function scriptBase(p){
 return {source_id:scriptSource(p)?.id??null,base_script:p.script_id??null};
}

function scriptPane(p){
 const active=scriptSource(p),draft=pendingScript(p),writable=!p.legacy&&!p.single_run;
 const scripts=(p.scripts||[]).filter(s=>s!==active).reverse();
 const title=draft?(p.script_id?'最新修订稿':'最新讨论稿'):active?'当前定稿':'剧本正文';
 const versions=scripts.length?`<button type="button" class="text-btn" data-versions>${icon('history',15)} 历史版本 (${scripts.length})</button>`:'';
 const pane=`<section class="panel script-pane">
  <header class="script-heading">
   <div><h2>${title}</h2>${active?`<span>保存于 ${e(date(active.created))} · ${e(active.content?.length||0)} 字符</span>`:''}</div>
   <div class="script-actions">${writable&&active?`<button type="button" class="button secondary" data-edit-script>${icon('pencil',15)} 编辑</button>`:''}
    ${writable&&draft?`<button id="adopt-script" type="button" class="button">${icon('check',17)} 采纳剧本</button>`:''}</div>
  </header>
  ${active?`<article tabindex="0" class="script-paper" aria-label="${title}">${scriptText(active.content)}</article>`:
    `<div class="blank-paper">${icon('file-text',32)}<h3>${writable?'从一个想法开始':'暂无剧本'}</h3>
     ${writable?`<p>在讨论区说出故事设想，或粘贴已有剧本。<br>保存的讨论稿会显示在这里。</p>
     <button class="button secondary" type="button" data-edit-script>${icon('pencil',16)} 粘贴或手写剧本</button>`:''}</div>`}
  <footer>${versions}<span>${draft&&writable?adoptionHint(p):p.script_id?'已定稿 · 讨论不会改变当前制作。':writable?'只有采纳后才会进入制作。':'只读项目'}</span></footer>
 </section>`;
 if(!writable)return `<div class="wide script-studio readonly" data-pane="script">${pane}</div>`;
 return `<div class="wide script-studio" data-pane="script" data-pid="${e(p.id)}" data-side="${active?'reader':'chat'}">
  <div class="switcher studio-switch"><button type="button" data-side-link="chat" aria-pressed="${!active}">讨论</button><button type="button" data-side-link="reader" aria-pressed="${!!active}">剧本正文</button></div>
  <section class="panel chat-room">
   <header><h2>${icon('chat',19)} 剧本讨论</h2><span title="仅发送消息时，使用本机 Codex 登录，附带项目规格、当前剧本和近期讨论">AI 编剧</span></header>
   <div class="chat-feed" role="log" aria-label="剧本讨论记录"></div>
   <div class="chat-compose">
    <div class="chat-error" role="alert" hidden></div>
    <div class="chat-input">
     <textarea rows="2" aria-label="给编剧发消息" placeholder="${active?'想改哪里？说说你的想法…':'输入故事设想、人物关系或小说原文…'}"></textarea>
     <div><span title="可用 ⌘ 或 Ctrl + Enter 发送">附带当前剧本和近期讨论</span>
      <button type="button" class="button secondary" data-stop-chat hidden>停止回复</button>
      <button type="button" class="button" data-send-chat disabled>发送 ${icon('send',15)}</button>
     </div>
    </div>
   </div>
  </section>
  ${pane}
 </div>`;
}

function writerWelcome(p){
 const has=!!scriptSource(p);
 const suggestions=has?['帮我审一遍剧本，先不改稿','给我三个更抓人的开场','保留剧情，改写对白使其更自然']:
  ['帮我构思三个故事方向','先和我讨论人物和冲突','根据以下内容写第一稿：'];
 return `<div class="chat-start"><h3>${has?'想从哪里开始改？':'想拍一个什么故事？'}</h3>
  <p>${has?'我会参考当前剧本。':'告诉我主角是谁、遇到了什么事，或者直接粘贴原文。'}${p.state==='讨论'?'讨论时只给建议，要求写稿或改稿时会另存新版。':'改稿会先给出建议稿，由你决定是否保存。'}</p>
  ${suggestions.map(s=>`<button type="button" data-suggest>${s}</button>`).join('')}</div>`;
}

function conversationHTML(p,room){
 if(!room.turns.length)return writerWelcome(p);
 return room.turns.map(t=>`<div class="chat-turn" data-turn="${e(t.id)}">
  <div class="chat-user">${e(t.message)}</div>
  <div class="chat-reply">
   ${room.running&&t.id===room.running?`<span class="typing" role="status">编剧正在回复…</span>`:
    t.error?`<span class="warn">${e(t.error)}</span> <button class="text-btn" type="button" data-reuse>重新编辑</button>`:
    `<div>${e(t.reply)}</div>
    ${t.draft_id?`<button class="text-btn" type="button" data-show-draft>${t.draft_id===scriptSource(p)?.id?'查看当前稿':'查看当时版本'} ${icon('arrow-right',14)}</button>`:''}
    ${t.proposal?'<p class="muted">原稿已变化或已定稿，建议稿尚未写入。</p><button type="button" class="text-btn" data-proposal>查看建议稿</button>':''}`}
  </div>
 </div>`).join('');
}

function editScript(p,initial,heading){
 const epoch=navigationEpoch,revise=p.state!=='讨论';
 showModal(`<div class="script-editor"><h2>${heading}</h2>
  <p class="muted">另存新版本，保留原稿。正文最多 60000 个字符，多章标题请各占一行，例如「第1章 初见」。</p>
  <textarea id="script-editor" aria-label="剧本正文" placeholder="在这里粘贴或编写完整剧本…" required>${e(initial)}</textarea>
  ${revise?'<p class="issue">保存后项目将回到讨论，暂停领取新制作任务。已提交的视频可能继续生成并计费，重新采纳后才会处理改动。</p>':''}
  <div class="modal-actions"><button type="button" class="button secondary" data-cancel>取消</button>
   <button type="button" class="button" data-submit>${revise?'保存并回到讨论':'保存讨论稿'}</button></div></div>`,async()=>{
   if(epoch!==navigationEpoch)return;
   const content=modalBody.querySelector('#script-editor').value.trim();
   if(!content||content.length>60000)throw Error('请填写完整剧本，最多 60000 个字符');
   const saved=await api('/api/projects/'+p.id+'/save-script',{...scriptBase(p),content,revise});
   if(epoch!==navigationEpoch)return;
   await openProject(p.id,'script');
   toast(saved.unchanged?'正文没有变化':'讨论稿已保存，尚未采纳');
  });
}

function showVersions(p,only){
 const active=scriptSource(p);
 const versions=(p.scripts||[]).filter(s=>s!==active&&(!only||s.id===only)).reverse();
 showModal(`<div class="script-history"><div class="panel-title"><h2>历史版本</h2>
   <button type="button" class="square" data-cancel aria-label="关闭">${icon('close',17)}</button></div>
  ${versions.map((s,i)=>`<details class="script-version" ${only?'open':''}>
    <summary>${s.id===p.script_id?'当前定稿':s.state==='conflict'?'冲突稿':s.state==='draft'?'历史讨论稿':'历史定稿'} · ${e(date(s.created))}</summary>
    ${!p.single_run&&!p.legacy?`<button class="button secondary" type="button" data-fork="${i}">基于此版编辑</button>`:''}
    ${scriptText(s.content)}</details>`).join('')}</div>`);
 modalBody.querySelectorAll('[data-fork]').forEach(b=>b.onclick=()=>{
  modal.close();
  editScript(p,versions[b.dataset.fork].content,'另存为新讨论稿');
 });
}

function setStudioSide(panel,side){
 panel.dataset.side=side;
 panel.querySelectorAll('[data-side-link]').forEach(b=>b.setAttribute('aria-pressed',String(side===b.dataset.sideLink)));
 if(side==='chat'){
  const feed=panel.querySelector('.chat-feed');
  if(feed.querySelector('.chat-turn'))feed.scrollTop=feed.scrollHeight;
 }
}

function wireDiscussion(p){
 const panel=view.querySelector('[data-pane="script"]');
 if(!panel||panel.dataset.wired)return;
 panel.dataset.wired='1';
 const source=scriptSource(p);
 const history=panel.querySelector('[data-versions]');
 if(history)history.onclick=()=>showVersions(p);
 if(!panel.dataset.pid)return;
 const input=panel.querySelector('textarea'),send=panel.querySelector('[data-send-chat]'),stop=panel.querySelector('[data-stop-chat]');
 const edit=panel.querySelector('[data-edit-script]'),adopt=panel.querySelector('#adopt-script');
 const feed=panel.querySelector('.chat-feed'),warning=panel.querySelector('.chat-error');
 const url='/api/projects/'+p.id+'/',key='flow.message.'+p.id;
 let room=null,sending=false,poll;
 const live=()=>panel.isConnected&&project?.id===p.id;
 function update(){
  const running=!!room?.running;
  send.disabled=sending||!room||!input.value.trim()||running;
  send.hidden=running;
  stop.hidden=!running;
  stop.disabled=false;
  if(adopt)adopt.disabled=sending||running;
  if(edit)edit.disabled=sending||running;
  input.setAttribute('aria-busy',String(running));
 }
 function rememberInput(){
  try{if(input.value)sessionStorage.setItem(key,input.value);else sessionStorage.removeItem(key)}catch{}
  update();
 }
 function fill(message){
  input.value=message;
  setStudioSide(panel,'chat');
  input.focus();rememberInput();
 }
 function error(message){
  warning.textContent=message;
  warning.hidden=!message;
 }
 function paint(){
  feed.innerHTML=conversationHTML(p,room);
  feed.scrollTop=room.turns.length?feed.scrollHeight:0;
  update();
 }
 async function read(){
  clearTimeout(poll);
  if(!live())return;
  try{
   const data=await api(url+'discussion');
   if(!live())return;
   if(data.source_id!==(source?.id??null)){
    if(modal.open||projectTab!=='script'){poll=setTimeout(read,2500);return}
    await openProject(p.id,'script');
    return;
   }
   const changed=!data.running||data.running!==room?.running;
   room=data;
   error('');
   if(changed)paint();else update();
   if(data.running)poll=setTimeout(read,1800);
  }catch(err){
   if(!live())return;
   error('讨论记录暂时无法读取，正在重新连接。');
   poll=setTimeout(read,4500);
  }
 }
 try{input.value=sessionStorage.getItem(key)||''}catch{}
 input.oninput=rememberInput;
 input.onkeydown=ev=>{
  if(ev.key==='Enter'&&!ev.isComposing&&(ev.metaKey||ev.ctrlKey)){
   ev.preventDefault();if(!send.disabled)send.click();
  }
 };
 panel.querySelectorAll('[data-side-link]').forEach(b=>b.onclick=()=>setStudioSide(panel,b.dataset.sideLink));
 if(edit)edit.onclick=()=>editScript(p,source?.content||'',source?'编辑剧本':'粘贴或手写剧本');
 if(adopt)adopt.onclick=()=>adoptScript(p);
 feed.onclick=ev=>{
  const b=ev.target.closest('button');
  if(!b)return;
  if(b.hasAttribute('data-suggest'))return fill(input.value?input.value+'\n'+b.textContent:b.textContent);
  const t=room.turns.find(t=>t.id===b.closest('[data-turn]')?.dataset.turn);
  if(!t)return;
  if(b.hasAttribute('data-reuse'))fill(t.message);
  if(b.hasAttribute('data-proposal'))editScript(p,t.proposal,'核对建议稿');
  if(b.hasAttribute('data-show-draft')){
   if(t.draft_id!==source?.id)return showVersions(p,t.draft_id);
   setStudioSide(panel,'reader');
   const paper=panel.querySelector('.script-paper');
   if(paper){paper.scrollTop=0;paper.focus()}
  }
 };
 send.onclick=async()=>{
  if(send.disabled)return;
  const typed=input.value,message=typed.trim();
  if(message.length>30000)return error('本条消息超过 30000 个字符，请分开发送。');
  sending=true;update();error('');
  try{
   await api(url+'discussion',{...scriptBase(p),message,request_id:crypto.randomUUID(),last_id:room.turns.at(-1)?.id??null});
   if(input.value===typed){input.value='';rememberInput()}
   setStudioSide(panel,'chat');
  }catch(err){
   if(live())toast(err.status?err.message:'发送状态待核对，已保留输入，请查看讨论记录');
  }finally{
   sending=false;await read();if(live())update();
  }
 };
 stop.onclick=async()=>{
  stop.disabled=true;
  try{await api(url+'stop-discussion',{request_id:room.running})}
  catch(err){toast(err.message)}
  await read();
 };
 read();
}
