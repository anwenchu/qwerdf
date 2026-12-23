// Shared line icons. No external font or asset requests.
const symbols={
 'arrow-left':'M20 12H4m7-7-7 7 7 7','arrow-right':'M4 12h16m-7-7 7 7-7 7','chevron-left':'m15 6-6 6 6 6','chevron-right':'m9 6 6 6-6 6','chevron-down':'m6 9 6 6 6-6',
 plus:'M5 12h14M12 5v14',close:'M6 6l12 12M18 6 6 18',search:'M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Zm-2 6 5 5',
 copy:'M10 8h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2ZM15 5V3H3v12h2',
 image:'M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM3 17l5-5 4 4 4-5 5 5M10 8a1 1 0 1 1-2 0 1 1 0 0 1 2 0Z',
 video:'M4 5h10q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2Zm12 5 6-4v12l-6-4',
 'file-text':'M5 3v18h14V8l-5-5H5Zm9 0v6h5m-10 4h6m-6 4h5',history:'M3 4v6h6M3.4 10a9 9 0 1 1 .7 6M12 7v5l3 2',
 clock:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v5l3 2',play:'M6 4.5v15L19 12z',pause:'M8 5v14m8-14v14',
 monitor:'M4 4h16q2 0 2 2v9q0 2-2 2H4q-2 0-2-2V6q0-2 2-2ZM8 21h8m-4-4v4',
 grid:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
 list:'M9 5h12M9 12h12M9 19h12M3 5h1m-1 7h1m-1 7h1',board:'M3 4h18v16H3zM9 4v16m6-16v16',
 bolt:'M14 2 4.5 13H11l-1 9 9.5-11H13z',log:'M2 5h20v14H2zM6 9l3 3-3 3m6 0h5',
 sliders:'M3 7h4m5 0h9M3 17h9m5 0h4M12 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Zm5 10a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z',
 film:'M3 4h18v16H3zM7 4v16M17 4v16M3 9h4m10 0h4M3 15h4m10 0h4M7 12h10',
 frame:'M3 8V4h5m8 0h5v4m0 8v4h-5m-8 0H3v-4M9 8h6v8H9z',
 folder:'M3 6q0-2 2-2h5l2 3h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2z',
 back:'M3 9h11a6 6 0 0 1 0 12h-3M9 3 3 9l6 6',check:'M4 12l5 5L20 6',
 alert:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v6m0 3h.01',
 sort:'M4 6h12M4 12h9M4 18h6M19 10v10m-3-3 3 3 3-3',
 layers:'m12 3 10 5-10 5L2 8l10-5ZM2 12l10 5 10-5M2 16l10 5 10-5',
 money:'M3 6h18v13H3zM3 10h18m-14 5h4',download:'M12 3v12m-5-5 5 5 5-5M3 15v5h18v-5',
};
function icon(name,size=18){
 return `<svg class="ui-icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="${name==='play'?'currentColor':'none'}" stroke="currentColor" stroke-width="${name==='pause'?3.8:1.8}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${symbols[name]||symbols.grid}"/></svg>`;
}
function preference(key,defaultValue){
 try{return localStorage.getItem('flow.'+key)||defaultValue}catch{return defaultValue}
}
function remember(key,value){try{localStorage.setItem('flow.'+key,value)}catch{}}
function projectLabel(p){
 return p.paused?'已暂停':p.release_review?.label||(p.state==='预览完成'?'待视听核验':p.state||'讨论');
}
function stateTone(p){
 if(p.paused)return 'neutral';
 if(p.release_review?.state==='unverified')return 'warn';
 if(p.release_review?.state==='failed'||p.identity_conflict)return 'bad';
 if(p.state==='完成'||p.release_review?.state==='passed')return 'good';
 return p.state==='预览完成'?'warn':'active';
}
function badge(label,tone='neutral'){return `<span class="badge ${tone}">${e(label)}</span>`}

// Workspace list, project creation and script handoff.

function homeSignature(projects){return JSON.stringify(projects.map(p=>[p.id,p.name,p.paused,p.state,p.duration,p.aspect,p.video_resolution,p.updated,p.identity_conflict,p.path,p.release_review]))}
async function refreshHomeConfig(){
 if(project||modal.open||busy)return;
 const epoch=navigationEpoch,sequence=++refreshSequence;
 try{
  const [config,data]=await Promise.all([api('/api/config'),api('/api/projects')]);
  if(epoch!==navigationEpoch||sequence<appliedRefreshSequence||project||modal.open||busy)return;
  appliedRefreshSequence=sequence;appConfig=config;connectionStatus(true);
  if(homeSignature(data.projects)!==homeProjectSignature)renderHomeProjects(data.projects);
 }catch(_){if(epoch===navigationEpoch&&sequence>=appliedRefreshSequence)connectionStatus(false)}
}

function promptFor(p){return `请为本地看板项目与我讨论并创作剧本。项目目录：${p.path}；项目 ID：${p.id}；时长 ${p.duration} 秒；画幅 ${p.aspect}。先用 nc-drama-script 创作。多章原文放在同一项目，保留章节标题并各占一行（如 ## 第1章 失约），共用人物设定，全稿统一确认。先明确给谁看、什么类型、希望结尾留下什么感受。比较两个具体开场，选一个让人立刻在意人物得失的写进正文。先拿掉角色名、布景和运镜，按片长只用动作和台词试演。人物现在想得到什么，哪一步可能让他付出代价？让人物的选择或新发现改变局面，留出看见、消化、回应的时间。对手的台词和反应换给另一个人也成立就重写。喜剧让人认真解决麻烦，结果偏偏违背预期。定稿前只读观众能看见和听见的内容。拿掉关键一拍，结尾还一样吗？指出最容易误读处，分开说为什么想看下去、看完有没有值得回看的细节。让首看就讲得通，回看能读出前面一个动作的另一层意思。没有就直说，不硬加反转。时间不够先删解释，保住人物做决定的一拍。先保持讨论状态，未经我明确确认不要启动制作。请将剧本草稿保存到项目 drafts 目录，并在看板服务目录 ~/Downloads/github/qwerdf/nc-video-flow 使用 python3 -m video_flow.cli --project-dir <项目目录> draft ${p.id} <草稿文件绝对路径> --base-script ${p.script_id||'none'} 登记。保留此处的写作基线，不能换成保存时的新版本。若返回 conflict，请保留冲突稿、对照最新定稿合并，勿直接确认。只有我明确确认后，才执行 python3 -m video_flow.cli --project-dir <项目目录> confirm ${p.id} <草稿版本ID>；然后核对看板状态并告知我结果。不要打印密钥。`}
function draftConflictNotice(p){
 const draft=(p.scripts||[]).filter(s=>s.state==='conflict').at(-1);
 if(!draft)return '';
 return `<details class="issue"><summary>有另存的冲突草稿 · 当前定稿未被覆盖</summary><p>草稿 ${e(draft.id)}，基于 ${e(draft.base_script||'尚未定稿')}。请在 Codex 对照当前定稿合并后另存。</p><div class="script">${e(draft.content)}</div></details>`;
}

let library=[],libraryMode=preference('library','list'),libraryOrder=preference('library-order','recent'),libraryFilter='';
if(!['name','created','recent'].includes(libraryOrder))libraryOrder='recent';
let lastLibraryCard=null;
function projectCover(p,hero=false){
 const id=p.release_review?.asset_id;
 if(id&&!p.identity_conflict){
  const lazy=!hero&&typeof IntersectionObserver!=='undefined';
  return `<video class="cover" muted playsinline preload="metadata" aria-hidden="true" ${lazy?'data-src':'src'}="${e(assetURL({id},p.id))}#t=0.1"></video>`;
 }
 return `<span class="cover illustration" aria-hidden="true">${icon('film',hero?104:28)}</span>`;
}
function renderHomeProjects(projects){
 const container=document.querySelector('#home-projects');
 if(!container)return;
 library=projects;
 homeProjectSignature=homeSignature(projects);
 const first=projects.find(p=>!p.identity_conflict),hero=document.querySelector('#spotlight');
 if(hero){
  hero.hidden=!first||!!libraryFilter.trim();
  hero.innerHTML=first?`${projectCover(first,true)}<div class="spot-shade"></div>
   <div class="spot-copy"><span class="spot-label">${icon('history',16)} 最近更新</span>
    <h2 title="${e(first.name)}">${e(first.name)}</h2>
    <div class="spot-meta">${icon('clock',15)} ${e(first.duration)} 秒<i></i>${icon('frame',16)} ${e(first.aspect)}<i></i>${e(first.video_resolution)}<i></i>${e(projectLabel(first))}</div>
    <div class="spot-actions"><button class="button" data-continue>进入工作台 ${icon('arrow-right',17)}</button>
     ${first.release_review?.asset_id?`<button class="button glass" data-watch>${icon('play',15)} 播放预览</button>`:''}</div>
   </div>`:'';
  hero.querySelector?.('[data-continue]')?.addEventListener('click',()=>openProject(first.id));
  hero.querySelector?.('[data-watch]')?.addEventListener('click',()=>watchProject(first));
 }
 renderLibrary(true);
}
function watchProject(p){
 showModal(`<div class="panel-title"><h2>${e(p.name)} · ${e(p.release_review.cut_label||'预览')}</h2><button class="square" type="button" aria-label="关闭" data-cancel>${icon('close')}</button></div>
 <video controls class="quick-preview" playsinline src="${e(assetURL({id:p.release_review.asset_id},p.id))}"></video>
 <div class="modal-actions">${badge(projectLabel(p),stateTone(p))}<button class="button" type="button" data-submit>查看审查 ${icon('arrow-right',16)}</button></div>`,()=>openProject(p.id,'review'));
 const player=modalBody.querySelector('video');
 modal.addEventListener('close',()=>player.pause(),{once:true});
 player.play().catch(()=>{});
}
// Only read preview files near the viewport, even in libraries with many projects.
let coverObserver;
function renderLibrary(updated=false){
 const container=document.querySelector('#home-projects');
 const term=libraryFilter.trim().toLowerCase();
 const shown=library.filter(p=>p.name.toLowerCase().includes(term));
 if(libraryOrder==='name')shown.sort((a,b)=>a.name.localeCompare(b.name,'zh-CN',{numeric:true}));
 else if(libraryOrder==='created')shown.sort((a,b)=>(b.created||'').localeCompare(a.created||''));
 const hero=document.querySelector('#spotlight'),counter=document.querySelector('#library-count');
 if(hero)hero.hidden=!!term||!hero.innerHTML;
 if(counter)counter.textContent=term?shown.length+' / '+library.length:shown.length;
 const heading=document.querySelector('#library-heading');
 if(heading)heading.textContent=term?'搜索结果':'全部项目';
 const search=document.querySelector('#search'),tools=document.querySelector('.library-tools');
 if(search?.parentElement)search.parentElement.hidden=!library.length&&!term;
 if(tools)tools.hidden=!library.length&&!term;
 // As the user refines a search, keep unchanged rows and their video decoders alive.
 const key=JSON.stringify([libraryMode,!!term,shown.map(p=>p.identity_conflict?p.path:p.id)]);
 if(!updated&&container.dataset?.rows===key)return;
 if(container.dataset)container.dataset.rows=key;
 coverObserver?.disconnect();
 const focused=document.activeElement?.dataset?.id;
 const list=libraryMode==='list';
 const cards=shown.map(p=>{
  if(p.identity_conflict)return `<article class="conflict-card issue" role="status"><b>已停止执行</b><h3>${e(p.name)}</h3><p>${e(p.state)}</p><p>${e(p.path)}</p>${p.id?'请将备份移出项目根目录，保留原项目。':''}</article>`;
  const subtitle=p.release_review?.cut_label||p.state;
  return `<button type="button" class="project-card" data-id="${e(p.id)}">
   <span class="thumb">${projectCover(p)}<span class="duration">${e(p.duration)}s</span></span>
   <span class="project-title" title="${e(p.name)}"><b>${e(p.name)}</b>${subtitle&&subtitle!==projectLabel(p)?`<small>${e(subtitle)}</small>`:''}</span>
   ${badge(projectLabel(p),stateTone(p))}
   <span class="spec">${e(p.duration)} 秒 · ${e(p.aspect)} · ${e(p.video_resolution)}</span>
   <time>${e(date(p.updated))}</time>${icon('chevron-right',17)}
  </button>`;
 }).join('');
 container.innerHTML=shown.length?`<div class="library-${list?'list':'grid'}">
  ${list?'<div class="library-labels"><span>项目名称</span><span>当前状态</span><span>视频规格</span><span>更新时间</span></div>':''}
  ${cards}</div>`:`<div class="empty">${icon(term?'search':'film',40)}<b>${term?'没有匹配的项目':appConfig?.scope==='single_run'?'暂无可查看的项目':'创建你的第一部短剧'}</b>
  <p>${term?'试试其他项目名。':appConfig?.scope==='single_run'?'当前服务仅显示本次授权的项目。':'点击「新建项目」，先与 Codex 讨论剧本，定稿后再进入制作。'}</p>
  ${term?'<button class="button secondary" data-clear>清空搜索</button>':''}</div>`;
 const covers=container.querySelectorAll('video[data-src]');
 if(typeof IntersectionObserver!=='undefined'&&covers.length){
  coverObserver=new IntersectionObserver((entries,observer)=>{
   entries.filter(entry=>entry.isIntersecting).forEach(({target})=>{
    observer.unobserve(target);
    target.src=target.dataset.src;
   });
  },{rootMargin:'150px'});
  covers.forEach(video=>coverObserver.observe(video));
 }
 container.querySelectorAll('[data-id]').forEach(x=>{
  x.onclick=()=>{lastLibraryCard=x.dataset.id;openProject(x.dataset.id)};
  if(x.dataset.id===focused)x.focus({preventScroll:true});
 });
 if(term)container.querySelectorAll('[data-clear]').forEach(x=>x.onclick=()=>{
  search.value=libraryFilter='';
  renderLibrary();search.focus();
 });
}
function switchButtons(name,options,active){
 return `<div class="switcher">${options.map(([value,symbol,label])=>`<button type="button" data-${name}="${value}" title="${label}" aria-label="${label}" aria-pressed="${active===value}">${icon(symbol,17)}</button>`).join('')}</div>`;
}
async function home(){
 setProjectAddress(null);
 pauseOtherMedia();
 const epoch=++navigationEpoch;
 clearInterval(timer);
 const returnTo=project?.id===lastLibraryCard?lastLibraryCard:null;
 project=null;segment=null;lastLibraryCard=null;
 globalThis.scrollTo?.(0,0);
 crumb.innerHTML='项目库';
 view.className='library';
 view.innerHTML='<p class="muted">正在读取项目…</p>';
 try{
  const [data,config]=await Promise.all([api('/api/projects'),api('/api/config')]);
  if(epoch!==navigationEpoch)return;
  appConfig=config;connectionStatus(true);
  view.innerHTML=`<div class="page-head"><h1>${config.scope==='single_run'?'本次执行项目':'项目工作台'}</h1>
   <label class="search-box">${icon('search',16)}<input id="search" type="search" autocomplete="off" placeholder="搜索项目" aria-label="搜索项目" aria-controls="home-projects"></label>
   <button class="button" id="new" ${config.scope==='single_run'?'hidden':''}>${icon('plus')} 新建项目</button></div>
   <section class="spotlight" id="spotlight" hidden></section>
   <div class="library-tools"><h2 aria-live="polite" aria-atomic="true"><span id="library-heading">全部项目</span><span class="count" id="library-count"></span></h2>
   <div class="tools">
    <label class="select-box">${icon('sort',16)}<select id="sort" aria-label="项目排序"><option value="recent">最近更新</option><option value="created">最新创建</option><option value="name">项目名称</option></select>${icon('chevron-down',14)}</label>
    ${switchButtons('layout',[['list','list','列表视图'],['grid','grid','网格视图']],libraryMode)}
   </div></div><div id="home-projects"></div>`;
  document.querySelector('#new').onclick=newProject;
  const search=document.querySelector('#search');
  search.value=libraryFilter;
  search.oninput=()=>{libraryFilter=search.value;renderLibrary()};
  search.onkeydown=event=>{
   if(event.isComposing)return;
   if(event.key==='Escape'&&search.value){
    event.preventDefault();search.value=libraryFilter='';renderLibrary();
   }
   if(event.key==='ArrowDown'){
    const first=view.querySelector('.project-card');
    if(first){event.preventDefault();first.focus()}
   }
  };
  const sort=document.querySelector('#sort');sort.value=libraryOrder;
  sort.onchange=()=>{libraryOrder=sort.value;remember('library-order',libraryOrder);renderLibrary()};
  const switches=view.querySelectorAll('[data-layout]');
  switches.forEach(b=>b.onclick=()=>{
   libraryMode=b.dataset.layout;remember('library',libraryMode);
   switches.forEach(x=>x.setAttribute('aria-pressed',String(x===b)));renderLibrary();
  });
  renderHomeProjects(data.projects);
  if(returnTo){
   const row=[...view.querySelectorAll('.project-card')].find(x=>x.dataset.id===returnTo);
   row?.focus({preventScroll:true});
   row?.scrollIntoView({block:'nearest'});
  }
  timer=setInterval(refreshHomeConfig,3000);
 }catch(err){if(epoch===navigationEpoch)showLoadFailure('项目库',err)}
}

function newProject(){
 const options=(items,selected)=>items.map(m=>`<option ${m===selected?'selected':''}>${e(m)}</option>`).join('');
 showModal(`<div class="panel-title"><h2>新建短剧</h2><button type="button" class="square" data-dismiss aria-label="关闭">${icon('close')}</button></div>
  <label for="name">项目名称</label><input id="name" autofocus autocomplete="off" placeholder="给你的故事起个名字" required>
  <div class="form-grid"><div><label for="duration">时长（秒）</label><input id="duration" type="number" value="60" min="1" max="3600" required></div>
   <div><label for="aspect">画幅</label><select id="aspect"><option value="9:16">9:16　竖屏</option><option value="16:9">16:9　横屏</option><option value="1:1">1:1　方形</option></select></div></div>
  <label for="video-model">视频模型</label><select id="video-model">${options(appConfig.video_models,appConfig.default_video_model)}</select>
  <div class="form-grid"><div><label for="video-resolution">视频分辨率</label><select id="video-resolution">${options(appConfig.video_resolutions,appConfig.default_video_resolution)}</select></div>
   <div><label for="budget">重做预算（美元）</label><input id="budget" type="number" min="0" step="0.01" value="10" aria-describedby="billing-note" required></div></div>
  <p class="muted" id="billing-note">创建后进入剧本讨论。图片使用内置 GPT Image。首拍单独计费，重做需逐镜确认。</p>
  <button class="text-btn" type="button" id="model-check">检查账号可用模型</button><span class="muted" id="model-check-result" role="status"></span>
  <div class="modal-actions"><button class="button secondary" data-cancel type="button">取消</button><button class="button" data-submit>创建项目</button></div>`,async()=>{
  const input=id=>document.querySelector('#'+id).value.trim();
  const p=await api('/api/projects',{name:input('name'),duration:input('duration'),aspect:input('aspect'),budget:input('budget'),video_model:input('video-model'),video_resolution:input('video-resolution')});
  libraryFilter='';
  await openProject(p.id);
 });
 const name=modalBody.querySelector('#name');
 name.oninput=()=>{
  const value=name.value.trim();
  name.setCustomValidity(!value?'请填写项目名称':Array.from(value).length>100?'项目名称最多 100 个字':
   value==='.'||value==='..'||/[\/\\\0]/.test(value)?'名称会用作文件夹名，请避开斜杠、反斜杠和单独的点号。':'');
 };
 wireModelCheck();
}
