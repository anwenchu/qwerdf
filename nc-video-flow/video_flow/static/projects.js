// Workspace list, project creation and script handoff.

function homeSignature(projects){return JSON.stringify(projects.map(p=>[p.id,p.name,p.paused,p.state,p.duration,p.aspect,p.updated,p.identity_conflict,p.path,p.release_review]))}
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

function promptFor(p){return `请为本地看板项目与我讨论并创作剧本。项目目录：${p.path}；项目 ID：${p.id}；时长 ${p.duration} 秒；画幅 ${p.aspect}。先用 nc-drama-script 创作。先明确给谁看、什么类型、希望结尾留下什么感受。比较两个具体开场，选一个让人立刻在意人物得失的写进正文。先拿掉角色名、布景和运镜，按片长只用动作和台词试演。人物现在想得到什么，哪一步可能让他付出代价？让人物的选择或新发现改变局面，留出看见、消化、回应的时间。对手的台词和反应换给另一个人也成立就重写。喜剧让人认真解决麻烦，结果偏偏违背预期。定稿前只读观众能看见和听见的内容。拿掉关键一拍，结尾还一样吗？指出最容易误读处，分开说为什么想看下去、看完有没有值得回看的细节。让首看就讲得通，回看能读出前面一个动作的另一层意思。没有就直说，不硬加反转。时间不够先删解释，保住人物做决定的一拍。先保持讨论状态，未经我明确确认不要启动制作。请将剧本草稿保存到项目 drafts 目录，并在看板服务目录 ~/Downloads/github/qwerdf/nc-video-flow 使用 python3 -m video_flow.cli --project-dir <项目目录> draft ${p.id} <草稿文件绝对路径> --base-script ${p.script_id||'none'} 登记。保留此处的写作基线，不能换成保存时的新版本。若返回 conflict，请保留冲突稿、对照最新定稿合并，勿直接确认。只有我明确确认后，才执行 python3 -m video_flow.cli --project-dir <项目目录> confirm ${p.id} <草稿版本ID>；然后核对看板状态并告知我结果。不要打印密钥。`}
function draftConflictNotice(p){
 const draft=(p.scripts||[]).filter(s=>s.state==='conflict').at(-1);
 if(!draft)return '';
 return `<details class="issue"><summary>有另存的冲突草稿 · 当前定稿未被覆盖</summary><p>草稿 ${e(draft.id)}，基于 ${e(draft.base_script||'尚未定稿')}。请在 Codex 对照当前定稿合并后另存。</p><div class="script">${e(draft.content)}</div></details>`;
}

function renderHomeProjects(projects){
 const container=document.querySelector('#home-projects');
 if(!container)return;
 homeProjectSignature=homeSignature(projects);
 container.innerHTML=projects.length?`<div class="project-grid">${projects.map(p=>p.identity_conflict
 ? `<article class="project-card" role="status"><b>已停止执行</b>
  <h3>${e(p.name)}</h3>
  <p>${e(p.state)}</p>
  <p class="muted">${e(p.path)}</p>
  <p>请将备份移出项目根目录，保留原项目。</p></article>`
 : `<article class="project-card" data-id="${e(p.id)}">
  <div class="card-top">
  <div class="icon">▧</div>
  <span class="badge ${p.release_review?.state==='failed'?'review-failed':''}">${e(p.paused?'已暂停':p.release_review?.label||(p.state==='预览完成'?'待视听核验':p.state))}</span>
  </div>
  <h3>${e(p.name)}</h3>
  <div class="muted">${e(p.duration)} 秒　·　${e(p.aspect)}${p.release_review?' · '+e(p.release_review.cut_label)+(p.paused?' · '+e(p.release_review.label):''):''}</div>
  <div class="project-foot">
  <span class="muted">更新于 ${e(date(p.updated))}</span>
  <span>↗</span>
  </div></article>`).join('')}</div>`:`<div class="empty"><b>你的故事，从这里开始</b>
  <p>创建一个项目，然后在 Codex 中讨论剧本。</p>
  </div>`;
 container.querySelectorAll('[data-id]').forEach(x=>x.onclick=()=>openProject(x.dataset.id));
}

async function home(){
 setProjectAddress(null);
 pauseOtherMedia();
 const epoch=++navigationEpoch;
 clearInterval(timer);
 project=null;
 segment=null;
 crumb.innerHTML='工作空间 <span>/</span> 全部项目';
 view.innerHTML='<p class="muted">正在读取项目…</p>';
 try{
  const [data,config]=await Promise.all([api('/api/projects'),api('/api/config')]);
 if(epoch!==navigationEpoch)return;
 appConfig=config;
 connectionStatus(true);
 view.innerHTML=`<div class="page-head">
  <div>
  <p class="eyebrow">YOUR WORKSPACE</p>
  <h1>${config.scope==='single_run'?'本次执行项目':'全部项目'}</h1>
  <p class="sub">${config.scope==='single_run'?'当前服务只处理授权项目，其他项目保留在本机。':'从一个故事开始，跟踪每一步创作。'}</p>
  </div>
  <button class="button" id="new" ${config.scope==='single_run'?'hidden':''}>＋ 新建项目</button>
  </div>
  <div id="home-projects">
  </div>`;
 document.querySelector('#new').onclick=newProject;
 renderHomeProjects(data.projects);
 timer=setInterval(refreshHomeConfig,3000)
 }catch(err){if(epoch===navigationEpoch)view.textContent=err.message}
}

function newProject(){
 showModal(`<h2>新建短剧</h2>
  <p>先确定基础信息，故事和人物可以稍后与 Codex 讨论。</p>
  <label>项目名称</label>
  <input id="name" placeholder="给你的故事起个名字" required>
  <div class="form-grid">
  <div>
  <label>时长（秒）</label>
  <input id="duration" type="number" value="60" min="1" max="3600">
  </div>
  <div>
  <label>画幅</label>
  <select id="aspect"><option>9:16</option><option>16:9</option><option>1:1</option></select>
  </div>
  </div>
  <label>视频模型</label>
  <select id="video-model">${appConfig.video_models.map(m=>`<option ${m===appConfig.default_video_model?'selected':''}>${e(m)}</option>`).join('')}</select>
  <button class="button secondary" type="button" id="model-check">检查账号可用模型</button>
  <p class="muted" id="model-check-result">按需查询，不生成视频。</p>
  <label>视频分辨率</label>
  <select id="video-resolution">${appConfig.video_resolutions.map(r=>`<option ${r===appConfig.default_video_resolution?'selected':''}>${e(r)}</option>`).join('')}</select>
  <label>图片模型</label>
  <p class="muted">GPT Image（内置）</p>
  <label>视频重做预算（美元）</label>
  <input id="budget" type="number" min="0" step="0.01" value="10">
  <div class="modal-actions">
  <button class="button secondary" data-cancel type="button">取消</button>
  <button class="button" data-submit>创建项目</button>
  </div>`,async()=>{
  const p=await api('/api/projects',{
   name:document.querySelector('#name').value,
   duration:document.querySelector('#duration').value,
   aspect:document.querySelector('#aspect').value,
   budget:document.querySelector('#budget').value,
   video_model:document.querySelector('#video-model').value,
   video_resolution:document.querySelector('#video-resolution').value
  });
  openProject(p.id)
 });
 wireModelCheck();
}
