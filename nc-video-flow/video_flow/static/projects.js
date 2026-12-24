// Shared line icons. No external font or asset requests.
const symbols={
 chat:'M4 4h16a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H9l-6 4V5a1 1 0 0 1 1-1ZM8 9h8m-8 4h5',
 pencil:'M14 5l5 5M4 20l4.5-1L21 6.5 17.5 3 5 15.5 4 20Z',
 send:'M12 20V4m-7 7 7-7 7 7',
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
 download:'M12 3v12m-5-5 5 5 5-5M3 15v5h18v-5',
};
function icon(name,size=18){
 return `<svg class="ui-icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="${name==='play'?'currentColor':'none'}" stroke="currentColor" stroke-width="${name==='pause'?3.8:1.8}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${symbols[name]||symbols.grid}"/></svg>`;
}
function preference(key,defaultValue){
 try{return localStorage.getItem('flow.'+key)||defaultValue}catch{return defaultValue}
}
function remember(key,value){try{localStorage.setItem('flow.'+key,value)}catch{}}
// The stored "制作中" phase also covers idle projects. Only the detail view has live jobs.
function productionLabel(p){
 if(p.paused||p.legacy||p.single_run?.terminal||!['制作中','剧本确定'].includes(p.state))return '';
 const waiting=p.progress?.waiting;
 const jobs=p.progress?.jobs||p.jobs||[];
 if(jobs.some(j=>j.state==='unknown'))return '任务待核实';
 if(jobs.some(j=>['running','submitting','submitted'].includes(j.state)))return '制作中';
 if(p.segments?.length&&p.segments.every(s=>s.paused))return '全部段落已暂停';
 if(waiting?.startsWith('已选段落制作结束'))return '已选段落完成';
 if(waiting?.startsWith('引擎停止'))return '引擎已暂停';
 if(waiting?.startsWith('有段落受阻'))return '有段落受阻';
 if(waiting?.includes('图片观察'))return waiting.includes('待核实')?'任务待核实':'制作中';
 if((p.automation_enabled??appConfig?.automation_enabled)===false){
  // The library knows the global switch, but cannot rule out in-flight work.
  return p.progress||p.jobs?'等待开启自动制作':'自动制作已关闭';
 }
 if(jobs.some(j=>j.state==='queued'))return '已排队';
 if(['等待本机领取剧本','等待 Codex 续作'].includes(waiting))return '等待 Codex 领取';
 return '';
}
function projectLabel(p){
 return p.paused?'已暂停':productionLabel(p)||p.release_review?.label||(p.state==='预览完成'?'待视听核验':p.state||'讨论');
}
function stateTone(p){
 if(p.paused)return 'neutral';
 const label=productionLabel(p);
 if(label&&label!=='制作中')return label==='有段落受阻'?'bad':'warn';
 if(p.release_review?.state==='unverified')return 'warn';
 if(p.release_review?.state==='failed'||p.identity_conflict)return 'bad';
 if(p.state==='完成'||p.release_review?.state==='passed')return 'good';
 return p.state==='预览完成'?'warn':'active';
}
function badge(label,tone='neutral'){return `<span class="badge ${tone}">${e(label)}</span>`}

// Workspace list, project creation and script handoff.

function homeSignature(projects){return JSON.stringify(projects.map(p=>[p.id,p.name,p.paused,projectLabel(p),p.state,p.duration_mode,p.api_seconds,p.duration,p.aspect,p.video_resolution,p.updated,p.identity_conflict,p.path,p.release_review]))}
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

function cutSeconds(value){return Number.isFinite(value)?String(Number(value.toFixed(3))):'—'}
function plannedShots(p){
 return p.paper_cut?.script_id===p.script_id&&p.paper_cut?.shot_count>0?p.paper_cut.shot_count:0;
}
function projectTime(p){
 if(!p.api_seconds)return p.duration+' 秒';
 const parts=[p.duration_mode==='dynamic'?'原片动态时长':'原片 '+p.api_seconds+' 秒/条'],actual=p.release_review?.timeline_duration;
 if(plannedShots(p)&&p.duration>0)parts.push('预剪 '+cutSeconds(p.duration)+' 秒');
 else if(Array.isArray(p.shots)&&!p.shots.length&&!actual)parts.push('待分镜估时');
 if(actual>0)parts.push('预览 '+cutSeconds(actual)+' 秒');
 return parts.join(' · ');
}
function draftConflictNotice(p){
 const draft=(p.scripts||[]).filter(s=>s.state==='conflict').at(-1);
 if(!draft)return '';
 return `<details class="issue"><summary>有另存的冲突草稿 · 当前定稿未被覆盖</summary><p>草稿 ${e(draft.id)}，基于 ${e(draft.base_script||'尚未定稿')}。在「剧本」页打开历史版本，核对当前定稿后再编辑另存。</p><div class="script">${e(draft.content)}</div></details>`;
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
    <div class="spot-meta">${icon('clock',15)} ${e(projectTime(first))}<i></i>${icon('frame',16)} ${e(first.aspect)}<i></i>${e(first.video_resolution)}<i></i>${e(projectLabel(first))}</div>
    <div class="spot-actions"><button class="button" data-continue>${first.state==='讨论'?'继续写剧本':'进入工作台'} ${icon('arrow-right',17)}</button>
     ${first.release_review?.asset_id?`<button class="button glass" data-watch>${icon('play',15)} 播放预览</button>`:''}</div>
   </div>`:'';
  hero.querySelector?.('[data-continue]')?.addEventListener('click',()=>openProject(first.id,first.state==='讨论'?'script':'overview'));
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
  const subtitle=p.release_review?.cut_label||(p.state==='制作中'?'':p.state);
  return `<button type="button" class="project-card" data-id="${e(p.id)}">
   <span class="thumb">${projectCover(p)}<span class="duration">${p.duration_mode==='dynamic'?'动态':p.api_seconds?e(p.api_seconds)+'s/条':e(p.duration)+'s'}</span></span>
   <span class="project-title" title="${e(p.name)}"><b>${e(p.name)}</b>${subtitle&&subtitle!==projectLabel(p)?`<small>${e(subtitle)}</small>`:''}</span>
   ${badge(projectLabel(p),stateTone(p))}
   <span class="spec">${e(projectTime(p))} · ${e(p.aspect)} · ${e(p.video_resolution)}</span>
   <time>${e(date(p.updated))}</time>${icon('chevron-right',17)}
  </button>`;
 }).join('');
 container.innerHTML=shown.length?`<div class="library-${list?'list':'grid'}">
  ${list?'<div class="library-labels"><span>项目名称</span><span>当前状态</span><span>视频规格</span><span>更新时间</span></div>':''}
  ${cards}</div>`:`<div class="empty">${icon(term?'search':'film',40)}<b>${term?'没有匹配的项目':appConfig?.scope==='single_run'?'暂无可查看的项目':'创建你的第一部短剧'}</b>
  <p>${term?'试试其他项目名。':appConfig?.scope==='single_run'?'当前服务仅显示本次授权的项目。':'点击「新建项目」，在剧本页讨论故事或粘贴已有剧本。'}</p>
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
  x.onclick=()=>{
   lastLibraryCard=x.dataset.id;
   const p=shown.find(p=>p.id===lastLibraryCard);
   openProject(lastLibraryCard,p?.state==='讨论'?'script':'overview');
  };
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

function concurrencyField(value){
 const max=appConfig?.max_segment_concurrency||6,initial=appConfig?.default_segment_concurrency||3;
 return `<label for="segment-concurrency">段落并发数</label>
  <select id="segment-concurrency" aria-describedby="concurrency-note">${Array.from({length:max},(_,i)=>{
   const n=i+1;
   return `<option value="${n}"${n===(value??initial)?' selected':''}>${n} 段${n===1?' · 顺序制作':n===initial?' · 默认':''}</option>`;
  }).join('')}</select>
  <p class="muted model-note" id="concurrency-note">先统一角色、场景和分镜，拍前复核段落衔接。独立镜可并行首拍，接动作镜要等前镜回片核对。</p>`;
}

function concurrencyValue(){
 const n=Number(modalBody.querySelector('#segment-concurrency').value);
 const max=appConfig?.max_segment_concurrency||6;
 if(!Number.isInteger(n)||n<1||n>max)throw Error(`段落并发数须为 1 至 ${max} 的整数`);
 return n;
}

function newProject(){
 const supportsConcurrency=Number.isInteger(appConfig?.max_segment_concurrency)&&appConfig.scope!=='single_run';
 showModal(`<div class="panel-title"><h2>新建短剧</h2><button type="button" class="square" data-dismiss aria-label="关闭">${icon('close')}</button></div>
  <label for="name">项目名称</label><input id="name" autofocus autocomplete="off" placeholder="给你的故事起个名字" required>
  <div class="form-grid"><div><label for="duration-mode">原片时长</label><select id="duration-mode" aria-describedby="duration-note">
   <option value="dynamic" selected>动态 · 逐条估时</option><option value="fixed">固定 · 统一秒数</option></select></div>
   <div><label for="aspect">画幅</label><select id="aspect"><option value="9:16">9:16　竖屏</option><option value="16:9">16:9　横屏</option><option value="1:1">1:1　方形</option></select></div></div>
  <div id="fixed-duration" hidden><label for="duration">每条原片时长（秒）</label><input id="duration" type="number" value="10" min="1" max="15" step="1" aria-describedby="duration-note" required disabled></div>
  ${supportsConcurrency?concurrencyField():''}
  ${codexModelField()}
  ${videoFields('video',appConfig.default_video_model,appConfig.default_video_resolution)}
  <p class="muted" id="duration-note">定稿后先做分镜和纸面预剪。动态模式按对白、动作和剪辑余量逐条确定时长，单条最长 15 秒。图片使用内置 GPT Image。重做需逐镜确认。</p>
  <div class="modal-actions"><button class="button secondary" data-cancel type="button">取消</button><button class="button" data-submit>创建项目</button></div>`,async()=>{
  const input=id=>document.querySelector('#'+id).value.trim();
  const dynamic=input('duration-mode')==='dynamic';
  if(dynamic&&!appConfig.duration_modes?.includes('dynamic'))throw Error('当前服务不支持动态时长。请更新本地服务并刷新页面，或改用固定时长。');
  const timing=dynamic?{duration_mode:'dynamic',api_seconds:15}:{api_seconds:input('duration')};
  const p=await api('/api/projects',{name:input('name'),...timing,aspect:input('aspect'),
   ...(supportsConcurrency?{segment_concurrency:concurrencyValue()}:{}),
   ...codexFormValues(),video_model:input('video-model'),video_resolution:input('video-resolution')});
  libraryFilter='';
  await openProject(p.id,'script');
 });
 const mode=modalBody.querySelector('#duration-mode');
 mode.onchange=()=>{
  const dynamic=mode.value==='dynamic';
  modalBody.querySelector('#fixed-duration').hidden=dynamic;
  modalBody.querySelector('#duration').disabled=dynamic;
 };
 const name=modalBody.querySelector('#name');
 name.oninput=()=>{
  const value=name.value.trim();
  name.setCustomValidity(!value?'请填写项目名称':Array.from(value).length>100?'项目名称最多 100 个字':
   value==='.'||value==='..'||/[\/\\\0]/.test(value)?'名称会用作文件夹名，请避开斜杠、反斜杠和单独的点号。':'');
 };
 wireCodexModel();
 wireVideoModel('video');
}
