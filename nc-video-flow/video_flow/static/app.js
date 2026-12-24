// Shared UI state, request handling and navigation. Loaded after the view files.

const view=document.querySelector('#view'), crumb=document.querySelector('#breadcrumb'), modal=document.querySelector('#modal'), modalBody=document.querySelector('#modal-body');
let project=null, segment=null, busy=false, timer=null, appConfig=null, homeProjectSignature='', navigationEpoch=0, refreshSequence=0, appliedRefreshSequence=0, previewDeferred=false;
const e=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function date(value){
 if(!value)return '—';
 // SQLite datetime('now') is UTC but omits the zone. Preserve explicit ISO offsets.
 const sqliteUTC=typeof value==='string'&&/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(value);
 const instant=new Date(sqliteUTC?value.replace(' ','T')+'Z':value);
 return Number.isFinite(instant.getTime())?instant.toLocaleString('zh-CN',{hour12:false}):'—';
}
const stages=['剧本','分镜','首帧','视频','剪辑','完成'];
const statusLabel=s=>({pending:'待处理',blocked:'需处理',candidate:'候选',selected:'已选用',needs_review:'待核对',historical:'历史版本'}[s]||s||'待处理');
function currentCodexJob(jobs){
 for(const state of ['running','unknown','queued']){
  const job=jobs.find(j=>j.kind==='codex'&&j.state===state);
  if(job)return job;
 }
 return undefined;
}
function rollbackReason(p){
 if(p.allowed_actions?.rollback===false)return p.allowed_actions.rollback_reason||'当前项目不允许回退';
 if(p.single_run?.terminal)return '单次执行已结束，无法回退。当前预览和素材已保留。';
 return p.legacy?'旧项目尚未完成接入核对，暂不能回退制作':'';
}
function assetAvailable(a){return a.file_present!==false&&a.file_present!==null}
function currentSegmentAsset(project,seg,asset){return asset.current??Boolean(project.legacy||(seg&&asset.segment_version===seg.version&&asset.script_id===seg.script_id))}
function assetPresenceSignature(p,segmentId=null){return JSON.stringify((p.assets||[]).filter(a=>!segmentId||a.segment_id===segmentId).map(a=>[a.id,a.file_present]))}
function missingAssetStatus(p,seg){
 const items=p.assets.filter(a=>a.segment_id===seg.id&&['image','video'].includes(a.kind)&&
  (p.legacy||(currentSegmentAsset(p,seg,a)&&['candidate','selected'].includes(a.state))));
 const missing=items.filter(a=>a.file_present===false).length,unknown=items.filter(a=>a.file_present===null).length;
 const pending=(p.events||[]).filter(event=>{
  if(event.kind!=='asset_file_restored'||!['pending','conflict'].includes(event.state))return false;
  try{return items.some(a=>a.id===JSON.parse(event.payload).request.asset_id)}catch(_){return false}
 }).length;
 return [missing?`文件缺失 ${missing} 个`:'',unknown?`文件状态待核实 ${unknown} 个`:'',pending?`素材恢复待核对 ${pending} 个`:''].filter(Boolean).join(' · ');
}
function handoffStatus(p,event){
 if(appConfig?.scope==='single_run'&&event.state==='pending')return '本次仅运行当前项目，不发送 Bot 通知。等待本机领取已确认的剧本。';
 let local=false;
 try{local=JSON.parse(event.payload||'{}').dispatch==='local'}catch{}
 if(local&&event.state==='pending'){
  if(p.paused)return '剧本已采纳，项目已暂停。准备好后点「继续项目」'+(p.automation_enabled?'。':'，并开启自动制作。');
  return p.automation_enabled?'剧本已采纳，等待本机调度 Codex。':'剧本已采纳。请在工作台顶部开启自动制作，本机将接手制作。';
 }
 if(event.state==='queued_local'){
  const wait=p.paused?'项目已暂停':p.automation_enabled===false?'自动制作未启用':null;
  if(wait)return `${local?'本机已登记定稿':'Bot 已领取交接'}，${wait}，Codex 等待继续。`;
  if(event.error&&!event.launch_attempts)return `Codex 暂未启动：${event.error}。`;
  return event.launch_attempts?`Codex 启动暂缓：${event.error||'等待重试'}。已尝试 ${event.launch_attempts} 次，将自动重试。`:local?'本机已登记定稿，等待 Codex 空闲。':'Bot 已领取交接，Codex 正在等待本地任务空闲。';
 }
 if(event.state==='delivery_unknown')return `Bot 交接结果不明：${event.error||'等待核实'}；不会自动重复发送。`;
 if(event.state==='accepted')return 'Webhook 已接收，等待 Bot 领取。';
 if(event.state==='sending')return '正在向 Bot 发送交接，等待结果。';
 if(event.error)return event.error;
 if(p.paused)return '剧本已确认，项目已暂停；交接等待恢复。';
 if(p.automation_enabled===false)return '剧本已确认，自动制作未启用；交接尚未发送。';
 return '剧本已确认，等待向 Grok Bot 交接。';
}
function activityText(event,p){
 const names={run_outcome:'本轮制作结束',
  single_run_reservation:'已占用本轮视频提交名额',
  single_run_policy:'已限定单次制作',
  codex_launch:'启动 Codex',
  codex_result:'Codex 交接结果',
  script_draft:'保存剧本草稿',
  script_draft_conflict:'另存冲突草稿',
  script_confirmed:'确认剧本',
  script_impact_pending:'等待分析剧本改动',
  script_impact_reviewed:'已分析剧本改动',
  script_revision:'修订剧本',
  script_sync_pending:'同步剧本',
  timeline_sync_pending:'等待核对引擎分镜',
  timeline_sync_confirmed:'已核对引擎分镜',
  segment_updated:'调整段落',
  segment_paused:'暂停本段',
  segment_resumed:'继续本段',
  take_choice:'更新选片',
  segment_concurrency_changed:'调整段落并发数',
  parallel_adopted:'保留进度并启用分段并行',
  parallel_handoff_verified:'已逐段核实原任务的推进凭据',
  parallel_batch:'安排段落并行制作',
  boundary_review:'完成拍前跨段设计审查',
  action_match:'接动作核对',
  segment_cut:'导出段落剪片',
  shot_updated:'调整镜头顺序',
  art_plan:'规划或复用首帧',
  art_ref_plan:'规划或复用参考图',
  art_ref_select:'选择参考图候选',
  art_frame_select:'选择首帧候选',
  art_import:'导入图片候选',
  art_reference:'接纳参考图',
  storyboard_write:'更新分镜内容',
  creative_write:'更新创作交接',
  segment_created:'创建段落',
  segment_script:'登记段落剧本原文',
  segment_script_invalidated:'段落原文待重新核对',
  job_created:'创建任务',
  progress_reconciled:'核对中断任务',
  progress_restored:'恢复运行中任务进度',
  video_submitting:'提交视频',
  video_result:'视频任务有结果',
  rollback_requested:'段落回退',
  preview_ready:'生成整片预览',
  preview_failed:'预览失败，等待排查',
  preview_stale:'预览已转为历史',
  local_continuation:'本地 Codex 续作',
  coordination_required:'需要协调',
  codex_model_changed:'修改 GPT 模型',
  video_settings_changed:'修改视频设置',
  video_settings_next:'下次提交使用新视频设置',
  video_settings_sync_pending:'同步视频设置',
  paused:'暂停项目',
  resumed:'继续项目',
  service_recovery:'服务恢复并核对任务',
  legacy_import:'导入旧项目索引',
  legacy_sync:'核对旧项目',
  legacy_migrated:'接入旧项目',
  hold_baseline:'记录停止基线',
  hold_release_reconciled:'核对解除记录',
  codex_finished:'Codex 任务结束'};
 const states={reserved:'已预留',blocked:'需处理',unknown:'结果待核实',waiting_visual_review:'等待附图审查',waiting_dependency:'等待前镜素材',waiting_provider:'等待视频结果',done:'本阶段已完成',recorded:'已记录',pending:'待处理',sending:'正在交接',accepted:'已送达',claimed:'已领取',queued_local:'等待本地处理',completed:'已完成',failed:'失败',conflict:'结果待核对',aborted:'未写入',delivery_unknown:'交接结果待核实',delivery_rejected:'交接被拒绝',superseded:'已被更新替代'};
 let payload={};try{const parsed=JSON.parse(event.payload||'{}');if(parsed&&typeof parsed==='object'&&!Array.isArray(parsed))payload=parsed}catch(_){}
 if(event.kind==='codex_model_changed'&&Object.hasOwn(payload,'model'))
  names.codex_model_changed=[payload.model||'默认 GPT 模型',payload.effort||'按任务自动',speedNames[payload.speed]||'标准'].join(' · ');
 if(event.kind==='segment_concurrency_changed'&&Number.isInteger(payload.segment_concurrency))
  names.segment_concurrency_changed='并发上限改为 '+payload.segment_concurrency+' 段';
 if(event.kind==='parallel_batch'&&Array.isArray(payload.segment_ids))
  names.parallel_batch='安排 '+payload.segment_ids.length+' 段进入并行队列';
 if(event.kind==='boundary_review'){
  const left=p.segments.find(s=>s.id===payload.left),right=p.segments.find(s=>s.id===payload.right);
  if(left&&right)names.boundary_review+=' · 第 '+left.position+' 段 → 第 '+right.position+' 段';
 }
 if(event.kind==='action_match'){
  const from=payload.pair?.previous?.engine_id,to=payload.pair?.current?.engine_id;
  if(from&&to)names.action_match+=' · '+from+' 末帧 → '+to+' 首帧';
 }
 names.work_deferred='阻断问题已记录，先继续其他段落';
 names.visual_request='首帧图片观察';names.visual_observation='首帧观察记录';states.running='进行中';states.unknown='结果待核实';
 names.asset_file_restored='素材文件恢复';
 names.video_dispatch='视频后台提交';
 const dispatchJob=event.kind==='video_dispatch'?(p.jobs||[]).find(j=>j.id===payload.job_id):null;
 const refs=dispatchJob||payload.request||payload;
 const segment=p.segments.find(s=>s.id===refs.segment_id),shot=p.shots.find(s=>s.id===refs.shot_id);
 const context=[segment?'段落 '+segment.position:null,shot?(shot.engine_id||'镜头 '+shot.position):null,event.kind==='rollback_requested'&&payload.target?'回退到'+payload.target:null].filter(Boolean).join(' · ');
 const label=event.kind==='creative_write'&&payload.target==='project.json'?'更新人物与风格':event.kind==='art_bind'?'绑定首帧':event.kind==='visual_request'&&payload.request?.scope==='reference'?'参考图观察':event.kind==='visual_observation'&&payload.scope==='reference'?'参考图观察记录':(names[event.kind]||'其他活动');
 const detail=event.error||(['preview_failed','coordination_required','local_continuation','work_deferred','run_outcome','codex_result'].includes(event.kind)&&typeof payload.reason==='string'?payload.reason:'');
 const state=event.kind==='video_dispatch'?({pending:'等待后台提交',claimed:'准备提交',completed:'提交处理结束',failed:'提交前未发送',unknown:'启动结果待核实',conflict:'队列记录损坏待核对'}[event.state]||states[event.state]||event.state):states[event.state]||event.state||'已记录';
 return label+(context?' · '+context:'')+' · '+state+(detail?' · '+detail:'');
}
let toastTimer;
function toast(s){
 const t=document.querySelector('#toast');
 t.textContent=s;t.classList.add('show');
 globalThis.clearTimeout?.(toastTimer);
 toastTimer=setTimeout(()=>t.classList.remove('show'),3500);
}
async function api(path,data){let r=await fetch(path,data===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});let v=await r.json();if(!r.ok)throw Object.assign(Error(v.error||'请求失败'),{status:r.status});return v}
function connectionStatus(connected,retrying=true){
 const local=document.querySelector('.local');
 const config=appConfig,scoped=config?.scope==='single_run';
 const newButton=document.querySelector('#new');
 if(newButton)newButton.hidden=scoped;
 const signature=JSON.stringify([connected,retrying,config]);
 if(local.dataset.signature===signature)return;
 local.dataset.signature=signature;
 if(!connected){local.innerHTML=retrying?'<span class="offline" role="status">连接中断，正在重试</span>':'<span class="offline">服务不可用</span>';return}
 const on=config?.automation_enabled,compat=config?.engine_compatibility;
 const bot=config?.bot_status==='disabled'?'已关闭':config?.bot_status==='invalid_url'?'地址格式无效':config?.bot_configured?'已配置':'未配置';
 const label=compat?.compatible===false?'引擎不可用':config?.simulation?'模拟环境':scoped?'单项目运行':'本地在线';
 const keys=Object.entries(config?.video_model_keys||{});
 const keyStatus=[['Grok','grok-'],['Seedance','doubao-seedance-']].map(([name,prefix])=>{
  const key=keys.find(([model])=>model.startsWith(prefix));
  return key?`<dt>${name} Key</dt><dd>${key[1]?'已配置':'未配置'}</dd>`:'';
 }).join('');
 local.innerHTML=`<details class="popover service"><summary><span class="status-dot ${compat?.compatible===false?'disconnected':''}"></span>${label} ${icon('chevron-down',14)}</summary>
  <div class="menu"><strong>本地服务</strong><dl>
  <dt>项目范围</dt><dd>${scoped?'仅当前项目':'全部项目'}</dd>
  ${keyStatus||`<dt>视频 Key</dt><dd>${config?.video_key_configured?'已配置':'未配置'}</dd>`}
  <dt>任务调度</dt><dd>本机服务</dd>
  <dt>Bot 通知</dt><dd>${scoped?'不发送':bot}</dd>
  <dt>自动制作</dt><dd>${on?'已开启':'未启用'}</dd></dl>
  ${config?.background_visual_review_verified===false?'<p class="warn">首帧 AI 质量待实作验证</p>':''}
  ${config?.background_av_review_verified===false?'<p class="warn">自动视听审查待核实</p>':''}
  ${compat?.compatible===false?`<p class="warn">${e(compat.reason||'请核对工作台和引擎版本。')}</p>`:''}</div></details>
  <button type="button" id="automation-toggle" aria-pressed="${!!on}" aria-label="${on?'关闭':'开启'}自动制作" ${!on&&compat?.compatible===false?'disabled':''}>${icon('bolt',16)} 自动制作 · ${on?'开':'关'} <span class="toggle-track"></span></button>`;
 local.querySelector('#automation-toggle')?.addEventListener('click',()=>{
  const enable=!config.automation_enabled;
  showModal(`<h2>${enable?'开启':'关闭'}自动制作</h2>${scoped?'<p>只影响当前单项目进程，不修改工作区开关，也不重置提交次数。</p>':''}<p>${enable?'开启后，本机将领取新定稿并继续未暂停的项目。首拍可能自动提交并计费，重做只执行已单独确认的请求。暂停的项目和引擎停止标记仍会保留。':'关闭生效后停止安排新任务，不再签发新的视频提交许可。已获许可或已发送的请求可能继续执行并计费。'}</p><div class="modal-actions"><button class="button secondary" type="button" data-cancel>取消</button><button class="button" type="button" data-submit>${enable?'开启':'关闭'}自动制作</button></div>`,async()=>{
   await api('/api/automation',{enabled:enable});
   appConfig=await api('/api/config');
   connectionStatus(true);
   const sync=()=>project?refresh():refreshHomeConfig();
   if(modal.open)modal.addEventListener('close',sync,{once:true});
   else sync();
   toast(appConfig.automation_enabled?'自动制作已开启':'自动制作已关闭');
  });
 });
}

function showModal(html,handler){
 modalBody.innerHTML=html;
 const heading=modalBody.querySelector('h2');
 if(heading&&modal.setAttribute){
  heading.id='dialog-title';
  modal.setAttribute('aria-labelledby',heading.id);
 }
 if(!modal.open)modal.showModal();
 const cancel=modalBody.querySelector('[data-cancel]');
 cancel?.addEventListener('click',()=>modal.close());
 modalBody.querySelector('[data-dismiss]')?.addEventListener('click',()=>modal.close());
 const submit=modalBody.querySelector('[data-submit]');
 if(!submit)return;
 submit.addEventListener('click',async ev=>{
  ev.preventDefault();
  if(submit.type==='submit'&&submit.form&&!submit.form.reportValidity())return;
  if(submit.disabled)return;
  submit.disabled=true;
  try{
   const result=await handler();
   if(result!==false&&modalBody.querySelector('[data-submit]')===submit)modal.close();
  }catch(err){
   if(!modal.open||modalBody.querySelector('[data-submit]')!==submit){toast(err.message);return}
   let message=modalBody.querySelector('.form-error');
   if(!message){
    message=document.createElement('p');message.className='form-error';message.setAttribute('role','alert');
    (submit.closest('.modal-actions')||submit).before(message);
   }
   message.textContent=err.message;
   submit.disabled=false;
  }
 });
}

// Translate only explicit workbench actions. Never echo a shell command or its output here.
const logActions={
 progress:'核对项目进度',context:'读取当前段和相邻段',guide:'核对本阶段制作要求',status:'查看项目状态',
 'storyboard-snapshot':'读取分镜和相邻镜头',
 'production-script':'核对制作稿','revision-context':'核对剧本版本',revise:'登记剧本修改',
 'creative-settings':'更新人物与场景设定',creative:'更新创作设计','production-plan':'登记制作计划',
 segment:'登记段落','segment-script':'登记段落剧本',shot:'登记镜头',shots:'批量登记本段镜头',storyboard:'更新分镜',
 timeline:'调整段落时间','timeline-sync':'核对时间轴','shot-order':'调整镜头顺序',
 'art-plan':'规划首帧','art-ref-plan':'规划参考图','art-import':'导入图片候选',
 'art-select':'选择首帧候选','art-ref-select':'选择参考图候选','art-bind':'绑定首帧',
 'visual-observe':'请求检查首帧','visual-reference':'请求检查参考图','visual-check':'核对图片检查记录',
 review:'登记审查结果','engine-review':'登记引擎审查结果',advance:'推进段落阶段',
 submit:'请求提交视频',retry:'请求重试视频','resume-retry':'核对原重试计划',
 preview:'请求制作预览','av-review':'读取剪辑审查记录'
};
function logAction(command){
 const match=String(command||'').match(/(?:^|&&|\|\||;|\s-lc\s+['"])\s*(?:[\w./-]+\/)?python[0-9.]*\s+(?:-B\s+)?-m\s+video_flow\.cli\s+(?:(?:--project-dir(?:\s+|=)(?:"[^"]*"|'[^']*'|[^\s;&|]+)|--port(?:\s+|=)\d+)\s+)*([a-z][a-z-]*)(?=\s|['"]|$)/);
 return match&&Object.hasOwn(logActions,match[1])?logActions[match[1]]:'';
}
function logText(value){
 if(typeof value!=='string')return '';
 const text=value.trim();
 if(/^(?:[\[{]|```|#!|Traceback |\/bin\/|(?:python3?|curl|bash|zsh)\s)/.test(text))return '';
 const terms={'nc-drama-director':'分镜指导','nc-drama-script':'编剧指导','nc-drama-art':'美术指导','nc-drama-post':'剪辑指导','nc-drama-review':'审查规则','nc-drama':'制作流程'};
 return text.replace(/\bnc-drama(?:-(?:director|script|art|post|review))?\b/g,key=>terms[key]).replace(/```[\s\S]*?(?:```|$)/g,'').replace(/\[([^\]\n]+)\]\([^)]+\)/g,'$1')
  .replace(/\/(?:Users|private|var|tmp|home)\/[^\s，。；、）)`]+/g,'本地文件')
  .replace(/\b[a-z]?[a-f\d]{24,}\b/gi,'…').replace(/[*`]{1,2}/g,'').trim();
}
function readableLog(content){
 const steps=new Map(),running=new Map();
 let message='',problem='',diagnostic='',ended=false;
 for(const line of content.split('\n')){
  let event;
  try{event=JSON.parse(line)}catch{
   if(/^\d{4}-\d\d-\d\dT\S+\s+ERROR\b/.test(line))diagnostic=/failed to refresh available models.*timed out/i.test(line)?
    '刷新模型列表超时。任务状态以工作台记录为准。':'包含程序错误记录，请对照本轮任务状态。';
   continue;
  }
  if(!event||typeof event!=='object')continue;
  const {type,item}=event;
  if(type==='turn.started'){ended=false;problem=''}
  if(type==='turn.failed')problem='Codex 报告本轮异常结束，具体原因请查看任务状态。';
  if(type==='error')diagnostic='Codex 报告过运行异常，详情见下方记录。';
  if(type==='turn.completed'||type==='turn.failed'){ended=true;running.clear()}
  if(type==='item.completed'&&item?.type==='agent_message'){
   const text=logText(item.text);
   if(text)message=text;
  }
  if(item?.type!=='command_execution')continue;
  const action=logAction(item.command);
  if(type==='item.started'&&action)running.set(item.id,action);
  if(type!=='item.completed')continue;
  const name=action||running.get(item.id);
  running.delete(item.id);
  if(!name)continue;
  const state=item.status==='failed'||(Number.isInteger(item.exit_code)&&item.exit_code!==0)?'未成功':
   item.exit_code===0||item.status==='completed'?'已执行':'结果待核实';
  steps.delete(name);
  steps.set(name,{name,state});
 }
 return {message,problem,diagnostic,ended,action:[...running.values()].pop(),steps:[...steps.values()].reverse().slice(0,6)};
}
function codexResult(p,job){
 const event=p.events?.find(x=>x.kind==='codex_result'&&x.id==='result-'+job.id);
 if(!event)return null;
 let reason='';
 try{reason=logText(JSON.parse(event.payload).reason)}catch{}
 return {state:event.state,reason};
}
function logJobDetail(job){
 const text=logText(job.detail);
 if(/^本地操作已结束|^Codex 运行中，进程/.test(text))return '';
 return text.replace(/；详情见 Codex 运行日志$/,'');
}
function runStatus(p,job){
 const result=codexResult(p,job);
 const states={running:'进行中',queued:'排队中',failed:'本轮失败',cancelled:'已取消',unknown:'状态待核实',completed:'本轮结束'};
 const outcomes={waiting_visual_review:'等待图片检查',waiting_dependency:'等待前镜素材',waiting_provider:'等待视频结果',blocked:'遇到阻断',unknown:'结果待核实',failed:'本轮失败',done:'本轮结束'};
 const label=(['completed','failed'].includes(job.state)&&outcomes[result?.state])||states[job.state]||'状态待核实';
 const attention=['unknown','failed'].includes(job.state)||['unknown','failed','blocked'].includes(result?.state);
 const tone=attention?(['failed','blocked'].includes(result?.state)||job.state==='failed'?'bad':'warn'):
  ['queued','running'].includes(job.state)?'active':'neutral';
 return {result,label,attention,tone};
}
function runOverview(p,job,progress,log){
 const live=job.state==='running',{result,label,attention}=runStatus(p,job);
 const rows=live&&progress&&job.script_id===progress.script_id?progress.segments||[]:[];
 const segment=job.segment_id?rows.find(s=>s.id===job.segment_id):(rows.length===1?rows[0]:null);
 const row=segment&&p.segments.find(s=>s.id===segment.id&&s.script_id===segment.script_id&&s.version===segment.version);
 const media=segment?.media;
 const scope=segment?'第 '+String(segment.position).padStart(2,'0')+' 段 · '+segment.stage:
  rows.length?'全片 '+rows.length+' 段 · '+rows.filter(x=>x.stage==='完成').length+' 段已完成':'';
 const detail=logJobDetail(job);
 let headline=result?.reason||detail||label;
 if(live)headline=log.action?'正在'+log.action:log.ended?'等待工作台核对本轮结果':
  scope||'Codex 正在处理，等待新的进度说明';
 if(job.state==='queued')headline='任务已登记，等待 Codex 启动';
 if(job.state==='unknown')headline='尚未核实这次运行的结果，请先核对原任务';
 const note=live&&progress?.waiting?progress.waiting:attention&&detail&&detail!==headline?detail:'';
 const subtitle=[headline===scope?'':scope,row?.title].filter(Boolean).join(' · ');
 const counts=!media?'':media.shots===0?'尚未登记镜头':
  `<span>镜头 <b>${e(media.shots)}</b></span><span>已绑定首帧 <b>${e(media.images)}</b></span><span>可用视频 <b>${e(media.videos)}</b></span>`;
 return `<div class="run-top"><span class="run-state ${attention?'attention':live?'live':''}">${e(label)}</span>
   <span>${e(p.name)} · ${job.updated?'任务更新于 '+e(date(job.updated)):'等待任务更新'}</span></div>
  <div class="run-headline">${e(headline)}</div>
  ${subtitle?`<div class="run-scope">${e(subtitle)}</div>`:''}
  ${counts?`<div class="run-counts">${counts}</div>`:''}
  ${note?`<div class="run-note">${e(note)}</div>`:''}`;
}
function runLogHTML(log){
 return `${log.message?`<section class="run-comment"><h3>Codex 最近的说明</h3><div>${e(log.message)}</div></section>`:''}
  ${log.problem?`<div class="run-note">${e(log.problem)}</div>`:''}
  ${log.steps.length?`<section class="run-actions"><h3>最近操作 <small>最新在前</small></h3>
   <ol>${log.steps.map(x=>`<li><span>${e(x.name)}</span><span class="${x.state==='已执行'?'':'attention'}">${e(x.state)}</span></li>`).join('')}</ol></section>`:''}
  ${!log.steps.length&&!log.message&&!log.problem?'<div class="run-empty">暂时没有新的制作记录。</div>':''}`;
}
async function showCodexLog(projectId,jobId){
 let p=project,job=p?.jobs.find(j=>j.id===jobId&&j.kind==='codex');
 if(!job||p.id!==projectId)return;
 const base='/api/projects/'+encodeURIComponent(projectId);
 const watching=()=>['queued','running','unknown'].includes(job.state);
 showModal(`<div class="run-log">
  <div class="run-title"><h2>Codex 运行记录</h2><button type="button" class="button secondary" data-cancel>关闭</button></div>
  <div id="run-overview"></div>
  <div class="run-body"><div id="readable-log"></div>
   <details><summary>技术日志 · 原始事件</summary><div id="log-diagnostic" class="run-note"></div><pre class="log" id="raw-log"></pre></details></div>
  <div class="run-footer"><span id="log-status" role="status">正在读取本机记录…</span>
  <button class="button secondary" type="button" id="refresh-log">立即刷新</button></div></div>`,async()=>{});
 const overview=modal.querySelector('#run-overview'),readable=modal.querySelector('#readable-log'),raw=modal.querySelector('#raw-log');
 const status=modal.querySelector('#log-status'),button=modal.querySelector('#refresh-log');
 let active=true,loading=false,progress=p.progress,content=null,log=readableLog(''),interval;
 const render=()=>{
  const html=runOverview(p,job,progress,log);
  if(overview.innerHTML!==html)overview.innerHTML=html;
 };
 render();
 const update=async()=>{
  if(!active||loading)return;
  loading=true;button.disabled=true;
  try{
   const [tail,tick]=await Promise.allSettled([api(base+'/jobs/'+encodeURIComponent(jobId)+'/log'),watching()?api(base+'/progress'):null]);
   if(!active)return;
   if(tick.status==='fulfilled'&&tick.value){
    progress=tick.value;
    const current=progress.jobs.find(x=>x.id===jobId);
    if(current)job={...job,...current};
    else{
     // A job leaving the active list might have failed, been cancelled or completed.
     const snapshot=await api(base);
     if(!active)return;
     const finished=snapshot.jobs.find(x=>x.id===jobId);
     if(!finished)throw Error('找不到这次任务');
     p=snapshot;job=finished;progress=snapshot.progress;
    }
   }
   const hints=[];
   if(tick.status==='rejected')hints.push('状态更新失败，保留上次记录');
   if(tail.status==='fulfilled'){
    const next=tail.value;
    if(next.content!==content){
     const parsed=readableLog(next.content);
     if(next.truncated&&!parsed.message)parsed.message=log.message;
     content=next.content;log=parsed;
     const html=runLogHTML(log);
     if(readable.innerHTML!==html)readable.innerHTML=html;
     modal.querySelector('#log-diagnostic').textContent=log.diagnostic;
     const atEnd=raw.scrollHeight-raw.scrollTop-raw.clientHeight<30;
     raw.textContent=content;if(atEnd)raw.scrollTop=raw.scrollHeight;
    }
    if(next.truncated)hints.push('仅显示近期记录');
   }else if(/日志尚未生成|日志不存在/.test(tail.reason?.message)){
    hints.push(watching()?'等待首次输出':'这次任务没有日志文件');
   }else hints.push('日志读取失败，保留上次记录');
   render();
   if(!watching())clearInterval(interval);
   hints.push(watching()?'每 3 秒自动刷新':'已停止自动刷新');
   status.textContent=hints.join(' · ');
  }catch{if(active)status.textContent='暂时无法更新，保留上次记录。'+(watching()?'稍后自动重试。':'请手动刷新。')}
  finally{loading=false;if(active)button.disabled=false}
 };
 if(watching())interval=setInterval(update,3000);
 modal.addEventListener('close',()=>{active=false;clearInterval(interval)},{once:true});
 button.onclick=update;
 await update();
}
function assetURL(a,projectId=project.id){return `/api/projects/${encodeURIComponent(projectId)}/assets/${encodeURIComponent(a.id)}`+(a.file_revision?'?v='+encodeURIComponent(a.file_revision):'')}

async function copy(text){await navigator.clipboard.writeText(text);toast('已复制到剪贴板')}

// Keep the project in the URL so independent tabs and bookmarks reopen the correct board.
let projectTab='overview',projectOrigin=null;
function setProjectAddress(id,replace=false,section=''){
 if(typeof location==='undefined')return;
 const hash=id?'#/project/'+encodeURIComponent(id)+(section&&section!=='overview'?'/'+section:''):'';
 if(hash===location.hash)return;
 const fromBoard=section.startsWith('segment/')&&projectOrigin?.id===id?projectOrigin.hash:null;
 history[replace?'replaceState':'pushState'](fromBoard?{fromBoard}:null,'',location.pathname+location.search+hash);
}
function setSegmentAddress(id,sid,shot,tab,replace){
 if(!replace&&view.className==='workbench'){
  projectOrigin={id,tab:projectTab,state:readBoardState(),scroll:globalThis.scrollY||0,hash:globalThis.location?.hash};
 }
 view.className='detail';
 const suffix='segment/'+encodeURIComponent(sid)+(shot?'/'+encodeURIComponent(shot):'')+(tab&&tab!=='media'?'?tab='+tab:'');
 setProjectAddress(id,replace,suffix);
}
function returnToProject(id){
 if(projectOrigin?.id===id&&history.state?.fromBoard===projectOrigin.hash)return history.back();
 return openProject(id);
}
function restoreAddress(){
 if(modal.open)modal.close();
 const match=/^#\/project\/(p[0-9a-f]{32})(?:\/(?:(script|media|review|activity)|segment\/([\w-]+)(?:\/([\w-]+))?(?:\?tab=(plan|reviews|script|observations|activity))?))?$/.exec(location.hash);
 if(match)return openProject(match[1],match[2]||'overview',match[3],match[4],match[5]);
 setProjectAddress(null,true);
 return home();
}
function missingProject(){
 setProjectAddress(null,true);
 toast('项目不存在或当前服务无法访问，已返回项目列表。');
 return home();
}
function showLoadFailure(scope,err){
 clearInterval(timer);
 project=null;segment=null;appConfig=null;
 connectionStatus(false,false);
 view.className='';
 view.innerHTML=`<section class="empty" role="alert">${icon('alert',32)}<b>无法读取${e(scope)}</b>
 <p>${e(err.message||'请检查本地服务是否已启动。')}</p>
 <button type="button" class="button" id="retry-read">重新读取</button></section>`;
 document.querySelector('#retry-read').onclick=restoreAddress;
}
async function openProject(id,tab,sid,shot,subtab){
 coverObserver?.disconnect();
 pauseOtherMedia();
 const epoch=++navigationEpoch;
 clearInterval(timer);
 const origin=segment&&projectOrigin?.id===id&&!sid?projectOrigin:null;
 if(!sid)projectOrigin=null;
 segment=null;
 projectTab=tab||(project?.id===id?projectTab:'overview');
 if(!sid)setProjectAddress(id,false,projectTab);
 if(project?.id!==id){
  cutSelection.clear();
  project=null;
  crumb.textContent='工作空间 / 项目';
  view.innerHTML='<p class="muted">正在读取项目…</p>';
 }
 try{
  const [p,config]=await Promise.all([api('/api/projects/'+encodeURIComponent(id)),appConfig||api('/api/config')]);
  if(epoch!==navigationEpoch)return;
  project=p;appConfig=config;connectionStatus(true);
  if(sid&&p.segments.some(s=>s.id===sid))openSegment(sid,shot,subtab);
  else{
   if(sid)setProjectAddress(id,true,projectTab);
   const returning=origin?.tab===projectTab;
   renderProject(returning?origin.state:null);
   globalThis.scrollTo?.(0,returning?origin.scroll:0);
  }
  timer=setInterval(refresh,3000);
 }catch(err){
  if(epoch!==navigationEpoch)return;
  if(err.status===404||err.status===403)return missingProject();
  showLoadFailure('项目',err);
 }
}
async function refresh(){
 if(!project||modal.open||busy)return;
 const epoch=navigationEpoch,sequence=++refreshSequence,id=project.id,revision=project.progress?.revision;
 const stale=()=>epoch!==navigationEpoch||sequence<appliedRefreshSequence||!project||project.id!==id||modal.open||busy;
 try{
  // Older service responses have no revision and continue to use status.
  const root='/api/projects/'+encodeURIComponent(id);
  const [snapshot,config]=await Promise.all([api(root+(revision?'/progress':'')),api('/api/config')]);
  if(stale())return;
  const changed=revision&&snapshot.revision!==revision;
  const p=changed?await api(root):revision?project:snapshot;
  if(stale())return;
  appliedRefreshSequence=sequence;
  appConfig=config;connectionStatus(true);
  if(segment){project=p;refreshSegment(p,segment.id);return}
  if(revision){
   if(changed||(previewDeferred&&!projectPreviewPlaying())){project=p;renderProject()}
   return;
  }
  if((previewDeferred&&!projectPreviewPlaying())||p.version!==project.version||
     p.automation_enabled!==project.automation_enabled||p.snapshot_warning!==project.snapshot_warning||
     p.frame_candidate_signature!==project.frame_candidate_signature||p.reference_candidate_signature!==project.reference_candidate_signature||
     assetPresenceSignature(p)!==assetPresenceSignature(project)||p.source_conflict!==project.source_conflict||
     JSON.stringify(p.source_review)!==JSON.stringify(project.source_review)||JSON.stringify(p.engine_hold)!==JSON.stringify(project.engine_hold)||
     JSON.stringify(p.segments.map(s=>s.frame_readiness_issue))!==JSON.stringify(project.segments.map(s=>s.frame_readiness_issue))){
   project=p;renderProject();
  }
 }catch(err){
  if(stale())return;
  if(err.status===404||err.status===403)return missingProject();
  connectionStatus(false);
 }
}

function startDashboard(){
 document.querySelector('#home').onclick=home;
 window.addEventListener('hashchange',restoreAddress);
 window.addEventListener('click',ev=>{
  document.querySelectorAll('.popover[open]').forEach(x=>{
   if(!x.contains(ev.target)||ev.target.closest('button'))x.open=false;
  });
 });
 window.addEventListener('keydown',ev=>{
  if(ev.key==='Escape')document.querySelectorAll('.popover[open]').forEach(x=>x.open=false);
 });
 return restoreAddress();
}
startDashboard();
