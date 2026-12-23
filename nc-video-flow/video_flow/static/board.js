// Project overview, notifications and actions.

function referenceCandidatesHTML(p){
 const candidates=p.reference_candidates||[];if(!candidates.length)return '';
 return '<section class="panel"><div class="panel-title"><h2>角色、场景与道具候选</h2></div><p class="muted">候选不代表已接纳或审查通过；旧设定的候选也会保留。</p><div class="media-grid">'+candidates.map(c=>{
  const url=`/api/projects/${encodeURIComponent(p.id)}/reference-candidates/${encodeURIComponent(c.plan_id)}/${encodeURIComponent(c.candidate_id)}/image`;
  const kind=({character:'角色',location:'场景',prop:'道具'})[c.kind]||'参考图';
  const state=referenceCandidateState(p,c);
  return `<div class="asset"><a href="${e(url)}" target="_blank" rel="noopener"><img loading="lazy" src="${e(url)}" alt="参考图候选" style="max-width:100%;max-height:300px;object-fit:contain"></a><p>${e(kind)} · ${e(c.engine_asset_id)} · ${e(c.candidate_id)}</p><p class="muted">${c.script_id===p.script_id?'当前剧本，设定需核对':'历史剧本'} · ${e(state)}</p></div>`;
 }).join('')+'</div></section>';
}
function referenceCandidateState(p,c){
 if(c.file_present===false)return '文件缺失，需核对';
 if(c.file_present===null)return '文件状态待核实';
 const matches=x=>x?.engine_asset_id===c.engine_asset_id&&x?.candidate_id===c.candidate_id&&x?.plan_id===c.plan_id;
 const request=(p.visual_requests||[]).find(x=>x.request?.scope==='reference'&&x.request?.script_id===c.script_id&&matches(x.request.candidate));
 if(request?.state==='running')return '图片观察进行中';
 if(request?.state==='unknown')return '图片观察结果待核实，不会自动重复';
 if(request?.state==='failed')return '图片观察失败，等待排查';
 const issue=(p.events||[]).some(event=>{if(event.kind!=='local_continuation'||event.state!=='pending')return false;try{const x=JSON.parse(event.payload||'{}');return x.reason==='参考图候选无法观察'&&x.script_id===c.script_id&&matches(x.candidate)}catch(_){return false}});
 if(issue)return '图片候选待排查';
 const observation=(p.visual_observations||[]).find(x=>x.scope==='reference'&&x.script_id===c.script_id&&matches(x.candidate));
 if(observation)return observation.context_state==='matched'?'已有观察记录，文件和审查仍需核对':'观察关联的设定已变化或待核实';
 return c.status==='approved'?'引擎记录已选，接纳与审查仍需核对':'已生成，待审查';
}

function timelineMismatch(project){
 if(!project.segments.length||project.api_seconds&&!plannedShots(project))return '';
 const end=Math.max(...project.segments.map(s=>Number(s.end))),target=Number(project.duration);
 if(!Number.isFinite(end)||!Number.isFinite(target)||Math.abs(end-target)<=0.05)return '';
 return `段落时间轴 ${end} 秒，项目目标 ${target} 秒；剪辑范围仍需核对。`;
}

function isolatedImportConflict(event){
 if(event.kind!=='art_import'||event.state!=='conflict')return false;
 try{return JSON.parse(event.payload||'{}').isolation_safe===true}catch{return false}
}

function boardProgress(p){
 const status=p.progress;if(!status)return '';
 const scope=item=>{
  const row=p.segments.find(s=>s.id===item.segment_id);
  const shot=p.shots.find(x=>x.id===item.shot_id);
  return [row?'段落 '+String(row.position).padStart(2,'0'):'',shot?.engine_id].filter(Boolean).join(' · ');
 };
 const jobs=status.jobs||[],latest=status.latest;
 const names={codex:'Codex',director:'Codex 分镜',script:'Codex 剧本',review:'Codex 审查',art:'Codex 美术',edit:'本机剪辑',video:'Grok 视频',video_retake:'Grok 视频重做'};
 const current=jobs.filter(j=>['running','submitting','submitted','queued'].includes(j.state));
 const first=current.find(j=>j.segment_id&&j.state!=='queued')||current.find(j=>j.state!=='queued')||current[0];
 const phase={running:'进行中',submitting:'提交中',submitted:'已提交',queued:'排队中'};
 const parts=[];
 if(first)parts.push([scope(first),names[first.kind]||first.kind,phase[first.state]].filter(Boolean).join(' · '));
 // The newest review and newest registered file can be hours apart.
 const review=(p.reviews||[]).find(r=>p.segments.some(s=>s.id===r.segment_id&&s.version===r.segment_version&&s.script_id===r.script_id&&s.stage===r.stage));
 const blocked=p.segments.filter(s=>s.status==='blocked'&&!s.repair_status&&!s.paused);
 const repairs=p.segments.filter(s=>s.repair_status&&!s.paused);
 for(const segment of repairs){
  parts.push([scope({segment_id:segment.id,shot_id:segment.repair_shot_id}),segment.repair_status].filter(Boolean).join(' · '));
 }
 if(status.waiting&&!status.single_run?.terminal){
  const media=blocked.length===1&&blocked[0].stage==='首帧'&&blocked[0].media;
  const covered=repairs.length&&(!blocked.length&&status.waiting.startsWith('有段落受阻')||
   repairs.some(s=>status.waiting.startsWith('第 '+s.position+' 段 · 图片观察进行中')));
  if(status.waiting==='有段落受阻，请查看卡片中的原因'&&media?.shots&&Number.isInteger(media.passed_images)){
   parts.push('首帧通过 '+media.passed_images+'/'+media.shots+' · 等待修复');
  }else if(!covered)parts.push(status.waiting);
 }
 if(review){
  const verdict=({pass:'通过',fail:'未通过',uninspected:'待检查'})[review.verdict]||'已记录';
  const previous=repairs.some(s=>s.id===review.segment_id&&(!review.shot_id||s.repair_shot_id===review.shot_id));
  parts.push([previous?'上次审查':'最近审查',scope(review),review.stage+verdict,date(review.created)].filter(Boolean).join(' · '));
 }
 if(latest)parts.push(['最近素材登记',scope(latest),({image:'首帧',video:'视频',preview:'整片预览'})[latest.kind]||latest.kind,date(latest.created)].filter(Boolean).join(' · '));
 const pending=jobs.filter(j=>j.state==='unknown'&&['codex','edit'].includes(j.kind));
 if(!parts.length&&!pending.length)return '';
 return '<section class="board-progress" aria-label="本轮进度">'+parts.map(label=>'<span>'+e(label)+'</span>').join('')+
  pending.map(j=>`<button class="button secondary" type="button" data-reconcile="${e(j.id)}">核对${e(names[j.kind])}退出凭据 · ${e(j.id.slice(-6))}</button>`).join('')+'</section>';
}
function wireReconciliation(p){
 view.querySelectorAll('[data-reconcile]').forEach(button=>button.onclick=async()=>{
  const epoch=navigationEpoch;
  button.disabled=true;
  try{
   const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/jobs/'+encodeURIComponent(button.dataset.reconcile)+'/reconcile',{});
   if(epoch!==navigationEpoch||project?.id!==p.id||segment)return;
   toast(result.reason||result.detail||'已核对原有凭据');
   await refresh();
  }catch(error){if(epoch===navigationEpoch)toast(error.message)}
  finally{button.disabled=false}
 });
}

const workspaceTabs=[
 ['overview','board','制作总览'],['script','file-text','剧本'],['media','image','素材库'],
 ['review','film','成片审查'],['activity','log','运行记录']
];
function projectSpecs(p){
 const media=e(p.aspect)+' <i></i> '+e(p.video_resolution);
 if(!p.api_seconds)return `<div class="project-spec">${e(p.duration)} 秒 <i></i> ${media} <i></i> ${p.segments.length} 段 · ${p.shots.length} 镜</div>`;
 const planned=plannedShots(p),registered=p.shots.filter(s=>s.engine_id).length;
 const estimate=p.duration_plan?.source==='plan'?`计划 ${p.duration_plan.count} 条 · `:'';
 const raw=p.duration_mode==='dynamic'?
  `${estimate}原片分镜已登记 ${registered} 条 · 已有视频 ${p.segments.reduce((sum,s)=>sum+(s.media?.videos??segmentCounts(p,s).videos),0)} 条`:
  `已登记原片计划 ${registered} 条`;
 const count=planned?`${p.segments.length} 个故事段 · 纸面分镜 ${planned} 镜 · ${raw}`
  :p.shots.length?`${p.segments.length} 段 · 已登记 ${registered} 镜`:'';
 return `<div class="project-spec">${e(projectTime(p))} <i></i> ${media}</div>`+
  (count?`<div class="project-spec">${e(count)}</div>`:'');
}
function projectHeaderHTML(p,current){
 const reserved=p.jobs.filter(j=>j.kind==='video_retake'&&j.state!=='cancelled').reduce((sum,j)=>sum+Number(j.cost||0),0);
 const readOnly=p.legacy?'disabled title="旧项目尚未完成接入核对"':'';
 return `<div class="wide page-head project-head">
  <div class="project-identity">
   <button class="square" id="back" title="全部项目" aria-label="返回全部项目">${icon('arrow-left',19)}</button>
   <div><div class="project-name"><h1>${e(p.name)}</h1>${badge(projectLabel(p),stateTone(p))}</div>
    ${projectSpecs(p)}</div>
  </div>
  <div class="project-actions">
   <button id="pause" class="button secondary" ${p.single_run?.terminal?'hidden disabled':readOnly}>${icon(p.paused?'play':'pause',15)}${p.legacy?'待核对':p.paused?'继续项目':'暂停项目'}</button>
   <details class="popover project-options"><summary class="button secondary" aria-label="项目设置">${icon('sliders',16)}<span>项目设置</span>${icon('chevron-down',14)}</summary>
    <div class="menu"><strong>${e(p.video_model)} · ${e(p.video_resolution)}</strong>
    ${runBudget(p,reserved)}
    <button id="video-settings" ${p.single_run?'hidden disabled':''}>${icon('video',16)} 视频设置</button>
    <button id="budget-edit" ${p.single_run?'hidden disabled':''}>${icon('money',16)} 调整重做预算</button>
    <p>${e(p.path)}</p><button id="copy-path">${icon('copy',16)} 复制项目路径</button>
    <p>更新于 ${e(date(p.updated))}</p></div></details>
  </div>
 </div>
 <nav class="wide project-tabs" aria-label="项目功能">${workspaceTabs.map(([key,symbol,title])=>`<button data-tab="${key}">${icon(symbol,17)}${title}${key==='activity'&&current?'<span class="status-dot"></span>':''}</button>`).join('')}</nav>`;
}

// Render headings and numbered dialogue only. Never interpret script text as HTML.
function scriptText(text){
 const lines=String(text||'').split(/\r?\n/).map(line=>{
  const heading=/^(#{1,3})\s+(.+)/.exec(line);
  if(heading)return `<h${heading[1].length+2}>${e(heading[2])}</h${heading[1].length+2}>`;
  if(!line.trim())return '';
  return `<p${/^D\d+\s/.test(line)?' class="dialogue"':''}>${e(line)}</p>`;
 });
 return `<div class="script screenplay">${lines.join('')}</div>`;
}

function pendingScript(p){
 if(p.state!=='讨论')return null;
 return (p.scripts||[]).filter(s=>s.state==='draft'&&(s.base_script??null)===(p.script_id??null)).at(-1);
}

function adoptionHint(p){
 if(p.paused)return '采纳后项目仍暂停。准备好后点「继续项目」'+(p.automation_enabled?'。':'，并开启自动制作。');
 return p.automation_enabled?'采纳后自动进入制作，视频首拍单独计费。':'自动制作已关闭。采纳后，可在工作台顶部开启。';
}

function scriptNextStep(p){
 if(p.state!=='讨论'||p.legacy||p.single_run)return '';
 const draft=pendingScript(p);
 if(!draft&&p.script_id)return '';
 return `<section class="panel script-next">
  <h2>${draft?(p.script_id?'修订稿待采纳':'剧本待采纳'):'开始写剧本'}</h2>
  <p>${draft?'已保存于 '+e(date(draft.created))+' · '+adoptionHint(p):'直接和 AI 编剧讨论，或者粘贴已有剧本。保存讨论稿不会启动制作。'}</p>
  <button type="button" class="button ${draft?'':'secondary'}" data-tab="script">${draft?'查看并采纳剧本':'进入剧本讨论'} ${icon('arrow-right',16)}</button>
 </section>`;
}

function adoptScript(p){
 const draft=pendingScript(p);
 if(!draft||p.legacy||p.single_run)return;
 if(appConfig&&appConfig.automation_enabled!==p.automation_enabled){
  toast('自动制作开关刚刚变更，请核对更新后的状态');
  return openProject(p.id,'script');
 }
 const epoch=navigationEpoch,starts=p.automation_enabled&&!p.paused;
 const payload={script_id:draft.id,version:p.version,automation_enabled:p.automation_enabled};
 showModal(`<h2>采纳这版剧本？</h2>
  <p>《${e(p.name)}》 · ${e(date(draft.created))} 保存 · ${e(draft.content.length)} 字符</p>
  <p>${p.script_id?'这版将替换当前定稿。系统会核对改动，保留已有素材，付费重拍仍需逐镜确认。':p.api_seconds?'这版将成为全片定稿。制作时先试读对白、安排动作和剪点，再按分镜确定预剪时长与原片条数。':'这版将成为全片定稿，Codex 会在制作时拆分段落和镜头。'}</p>
  <p class="${starts?'issue':'muted'}">${adoptionHint(p)}${starts?`<br>${e(p.video_model)} · ${e(p.video_resolution)}。重做预算不限制首拍费用。`:''}</p>
  <div class="modal-actions"><button type="button" class="button secondary" data-cancel>取消</button>
  <button type="button" class="button" data-submit>${starts?'采纳并开始制作':'确认采纳'}</button></div>`,async()=>{
   if(epoch!==navigationEpoch)return;
   try{
    await api('/api/projects/'+encodeURIComponent(p.id)+'/adopt-script',payload);
   }catch(err){
    if(err.status!==409)throw err;
    if(epoch===navigationEpoch){
     await openProject(p.id,'script');
     toast(err.message||'剧本或项目设置有变化，请核对最新状态再采纳');
    }
    return;
   }
   if(epoch!==navigationEpoch)return;
   await openProject(p.id,'overview');
   toast(p.paused?'已采纳，项目保持暂停':starts?'已采纳，已交给本机调度':'已采纳，等待开启自动制作');
  });
}

function mediaPane(p){
 const multi=hasChapters(p);
 const sections=p.segments.map(s=>{
  const gallery=shotGallery(p,s);
  return gallery?`<section class="panel"><div class="panel-title"><h2>${multi?e(chapterLabel(s))+' · 段落 ':''}${e(String(s.position).padStart(2,'0'))}　${e(s.title)}</h2></div>${gallery}</section>`:'';
 }).join('');
 const references=referenceCandidatesHTML(p);
 return `<div class="wide stack" data-pane="media">${sections}${references}<div class="section-heading" hidden></div>
  ${!sections&&!references?`<div class="empty">${icon('image',32)}<b>还没有镜头素材</b>
  <p>${p.state==='讨论'?'采纳剧本并开始制作后，首帧和视频会按段落出现在这里。':'首帧和视频会按段落出现在这里。'}</p>
  <button class="button secondary" type="button" data-tab="${p.state==='讨论'?'script':'overview'}">${p.state==='讨论'?'查看剧本':'查看制作进度'} ${icon('arrow-right',15)}</button></div>`:''}</div>`;
}
function selectProjectTab(tab,navigate=true){
 projectTab=tab;
 view.dataset.tab=tab;
 const withPreview=tab==='overview'||tab==='review';
 if(navigate){
  setProjectAddress(project.id,false,tab);
  globalThis.scrollTo?.(0,0);
  if(!withPreview)pauseOtherMedia();
  view.querySelector('.project-tabs [data-tab="'+tab+'"]')?.scrollIntoView({block:'nearest',inline:'nearest'});
 }
 view.querySelectorAll('[data-pane]').forEach(x=>x.hidden=x.dataset.pane!==tab);
 if(tab==='script')wireDiscussion(project);
 const preview=view.querySelector('#project-preview');
 if(preview)preview.hidden=!withPreview;
 view.querySelectorAll('.project-tabs [data-tab]').forEach(b=>{
  if(b.dataset.tab===tab)b.setAttribute('aria-current','page');
  else b.removeAttribute('aria-current');
 });
}

function handoffAlertsHTML(p){
 const rejected=p.events.filter(x=>['script_confirmed','preview_ready','coordination_required','budget_blocked'].includes(x.kind)&&x.state==='delivery_rejected');
 const uncertain=p.events.filter(x=>x.kind!=='script_confirmed'&&['preview_ready','coordination_required','budget_blocked'].includes(x.kind)&&x.state==='delivery_unknown');
 return `${p.snapshot_warning?`<div class="issue" style="margin-bottom:20px">${e(p.snapshot_warning)}；请以本页面为准，系统会自动重试更新项目状态文件。</div>`:''}
  ${rejected.map(event=>`<div class="issue" style="margin-bottom:20px">Bot 通知未接收：${e(activityText(event,p))}。${event.error?.includes('交接事件数据无效')?'请检查项目记录。':appConfig?.bot_status!=='configured'?'通知未启用，不会重发。':`检查配置后可重试。 <button class="button secondary" data-retry-handoff="${e(event.id)}">重新排队</button>`}</div>`).join('')}
  ${uncertain.map(event=>`<div class="issue" style="margin-bottom:20px">Bot 通知结果不明：${e(activityText(event,p))}；请先核实，不会自动重发。</div>`).join('')}
  ${p.events.filter(x=>['rollback_requested','video_result','preview_failed','local_continuation'].includes(x.kind)&&x.state==='conflict').map(x=>`<div class="issue" style="margin-bottom:20px">本地续作记录损坏待核对（${e(x.id)}）；保留原记录，其他任务可继续。</div>`).join('')}`;
}

function syncAlertsHTML(p){
 return `${p.events.filter(x=>x.kind==='video_settings_sync_pending'&&x.state==='pending').map(x=>`<div class="issue" style="margin-bottom:20px">视频设置等待同步${x.error?'：'+e(x.error):''}；同步前不会提交视频。</div>`).join('')}
  ${p.events.some(x=>x.kind==='timeline_sync_pending'&&x.state==='pending')?`<div class="issue" style="margin-bottom:20px">段落或镜头已调整，等待 Codex 同步并核对引擎分镜；同步前不会提交受影响段落的新视频，其他段落和临时预览可继续。</div>`:''}
  ${p.events.some(x=>['storyboard_write','creative_write','art_bind','art_reference','art_ref_select','art_frame_select','art_import'].includes(x.kind)&&['pending','conflict'].includes(x.state)&&!isolatedImportConflict(x))?'<div class="issue" style="margin-bottom:20px">创作、分镜或图片写入结果待核对；当前不能审查、推进或提交新视频。</div>':''}
  ${p.events.filter(isolatedImportConflict).map(x=>`<div class="issue" style="margin-bottom:20px">图片导入冲突已隔离（${e(x.id)}）；该素材需核对，其他可执行工作可继续。不会重复生成。</div>`).join('')}
  ${p.events.filter(x=>['production_plan','engine_review'].includes(x.kind)&&['pending','conflict','not_started'].includes(x.state)).map(x=>`<div class="issue" style="margin-bottom:20px">${x.kind==='production_plan'?'制作计划':'引擎审查'}
  ${x.state==='pending'?'正在写入或结果待核实':x.state==='not_started'?'进程未启动，可修复后使用原请求重试':'写入未完成，需核对'}（${e(x.id)}）${x.error?'：'+e(x.error):''}；${x.state==='not_started'?'请先修复启动环境。':'先检查 Codex 任务和引擎记录，不要重复写入。'}</div>`).join('')}`;
}

function holdAlertsHTML(p){
 return `${p.engine_hold?`<div class="issue" style="margin-bottom:20px">引擎停止标记仍生效：${e(p.engine_hold.reason)}。不会因迁移或预算变化自动解除。</div>`:''}
  ${p.source_conflict?`<div class="issue" style="margin-bottom:20px">${e(p.source_conflict)}；不要依据旧看板索引覆盖原文件，请先核对。</div>`:''}
  ${p.hold_reconcile?`<div class="issue" style="margin-bottom:20px">停止核对：${p.hold_reconcile.baseline_recorded?'已记录原停止标记基线':'尚未记录原停止标记基线'}；${p.hold_reconcile.release_verified?(p.paused?'解除记录已核对，项目仍需单独继续':'解除记录已核对'):p.engine_hold?'停止标记仍生效':'解除记录尚未核对'}。${p.paused&&p.engine_hold&&!p.hold_reconcile.baseline_recorded&&!p.source_conflict?'<button class="button secondary" id="hold-baseline">记录停止基线</button>':''}
  ${p.paused&&!p.engine_hold&&p.hold_reconcile.baseline_recorded&&!p.hold_reconcile.release_verified?'<button class="button secondary" id="hold-reconcile">核对解除记录</button>':''}</div>`:''}`;
}

function projectWarningsHTML(p){
 const pending=p.events.find(x=>x.kind==='script_confirmed'&&['pending','sending','accepted','delivery_unknown','queued_local'].includes(x.state));
 const unknownVideo=p.jobs.filter(j=>['video','video_retake'].includes(j.kind)&&j.state==='unknown');
 const unknownShots=[...new Set(unknownVideo.map(j=>p.shots.find(x=>x.id===j.shot_id)?.engine_id).filter(Boolean))].join('、');
 return `${!p.legacy&&unknownVideo.length?`<div class="issue" style="margin-bottom:20px">${unknownVideo.length} 个视频任务结果不明${unknownShots?'（'+e(unknownShots)+'）':''}；其中 ${unknownVideo.filter(j=>!j.remote_id).length} 个缺少远端 ID。需先核实，不能重复提交。</div>`:''}
  ${p.engine_dir==='.'&&p.source_review&&Object.keys(p.source_review).length?`<div class="issue" style="margin-bottom:20px">原项目审查记录（有效性待重新核对）：${p.source_review.error?e(p.source_review.error):[['script','剧本'],['director','导演'],['art','美术'],['preflight','生成前']].filter(([key])=>p.source_review[key]).map(([key,label])=>`${label} ${e(({pass:'记录为通过',fail:'记录为未通过',uninspected:'未检查'}[p.source_review[key]]||'未知'))}`).join('；')}。</div>`:''}
  ${!p.legacy&&timelineMismatch(p)?`<div class="issue" style="margin-bottom:20px">${e(timelineMismatch(p))}</div>`:''}
  ${p.legacy?`<div class="issue" style="margin-bottom:20px">旧项目已只读接入并暂停。保留原始素材和审查；${unknownVideo.length} 个视频任务结果不明（${e(unknownShots)||'镜头待核对'}），不能重复提交。视频重做预算 $${e(p.budget)}。${timelineMismatch(p)?' '+e(timelineMismatch(p)):''}</div>`:''}
  ${p.events.some(x=>x.kind==='script_impact_pending'&&x.state==='pending')?'<div class="issue" style="margin-bottom:20px">新版剧本已确认，等待 Codex 核对受影响段落；已有视频继续完成，新的视频提交暂缓。</div>':''}
  ${pending&&!p.single_run?.terminal?`<div class="issue" style="margin-bottom:20px">${e(handoffStatus(p,pending))}</div>`:''}
  ${p.events.filter(x=>x.state==='failed'&&x.launch_attempts>0).map(x=>`<div class="issue" style="margin-bottom:20px">Codex 自动启动未完成：${e(x.error)}。</div>`).join('')}`;
}

function codexJobsHTML(p,current){
 const jobs=p.jobs.filter(j=>j.kind==='codex'&&j.id!==current?.id);
 const row=j=>{
  const {label,tone,result}=runStatus(p,j);
  const segment=p.segments.find(s=>s.id===j.segment_id);
  const scope=[segment?'第 '+String(segment.position).padStart(2,'0')+' 段':'',p.shots.find(x=>x.id===j.shot_id)?.engine_id].filter(Boolean).join(' · ');
  return `<button type="button" class="job-row" data-codex-log="${e(j.id)}">
   <span class="job-meta">${badge(label,tone)} <time>${e(date(j.updated))}</time> ${e(scope)}</span>
   <span class="job-summary">${e(result?.reason||logJobDetail(j)||'查看本轮操作')}</span>${icon('chevron-right',16)}
  </button>`;
 };
 return `${current?`<section class="panel">
  <div class="panel-title">
  <h2>${current.state==='unknown'?'Codex 状态待核实':current.state==='queued'?'Codex 任务排队中':'Codex 正在处理'}</h2>
  <button id="showlog" class="button secondary">查看运行日志</button>
  </div>
  <p class="script">${e(logJobDetail(current)||(current.state==='queued'?'等待启动':'点击查看运行日志，了解本轮进度。'))}</p>
  <p class="muted">最后更新 ${e(date(current.updated))}</p>
  </section>`:''}
  ${jobs.length?`<section class="panel job-history">
   <div class="panel-title"><h2>Codex 任务记录</h2><span class="muted">${jobs.length} 条 · 最新在前</span></div>
   ${jobs.slice(0,8).map(row).join('')}
   ${jobs.length>8?`<details class="older-jobs"><summary>更早的 ${jobs.length-8} 条记录</summary>${jobs.slice(8).map(row).join('')}</details>`:''}
  </section>`:''}`;
}

function recentActivityHTML(p){
 return `<section class="panel" style="margin-top:22px">
  <div class="panel-title">
  <h2>最近活动</h2>
  <span class="muted">最近 ${Math.min(p.events.length,5)} 条</span>
  </div>
  ${p.events.length?p.events.slice(0,5).map(x=>`<div class="shot">
  <span>${e(activityText(x,p))}</span>
  <span class="muted">${e(date(x.updated))}</span>
  </div>`).join(''):'<p class="muted">暂无活动记录</p>'}</section>`;
}

function wireProjectActions(p,current){
 wireReconciliation(p);installCutNavigator(p);installAvReview(p);renderReferenceObservations(p);
 document.querySelector('#hold-baseline')?.addEventListener('click',async()=>{
  try{
   await api(`/api/projects/${p.id}/hold-baseline`,{});toast('基线已记录；项目仍暂停');
   await openProject(p.id)
  }catch(err){toast(err.message)}
 });
 document.querySelector('#hold-reconcile')?.addEventListener('click',async()=>{
  try{
   await api(`/api/projects/${p.id}/hold-reconcile`,{note:'核对引擎解除记录、原停止标记和来源文件'});toast('解除记录已核对；项目仍暂停');
   await openProject(p.id)
  }catch(err){toast(err.message)}
 });
 document.querySelector('#back').onclick=home;
 document.querySelector('#copy-path').onclick=()=>copy(p.path).catch(()=>toast('复制失败，请手动选择项目路径'));
 document.querySelectorAll('[data-retry-handoff]').forEach(button=>button.addEventListener('click',async()=>{
  try{
   await api(`/api/projects/${p.id}/events/${encodeURIComponent(button.dataset.retryHandoff)}/retry-delivery`,{});toast('已重新排队；自动交接启用后发送');
   await openProject(p.id)
  }catch(err){toast(err.message)}
 }));
 wireProjectCosts(p);
 document.querySelector('#showlog')?.addEventListener('click',()=>showCodexLog(p.id,current.id));
 document.querySelectorAll('[data-codex-log]').forEach(b=>b.onclick=()=>showCodexLog(p.id,b.dataset.codexLog));
 document.querySelector('#pause').onclick=async event=>{
  const button=event.currentTarget;
  if(button.disabled)return;
  const epoch=navigationEpoch;
  button.disabled=true;
  try{
   await api(`/api/projects/${p.id}/pause`,{paused:!p.paused});
   if(epoch!==navigationEpoch||segment)return;
   await openProject(p.id);
   if(project?.id===p.id)toast(!p.paused?'已暂停本项目，已提交的视频可能继续生成':
    projectLabel(project)==='等待开启自动制作'?'已解除项目暂停，还需开启自动制作':'已解除项目暂停');
  }catch(err){button.disabled=false;toast(err.message)}
 };
 wireSegmentCards(p);
}

// Preserve what the user is inspecting across status refreshes. Never reuse a
// review fold for a different cut, nor a warning from a different segment.
function readBoardState(){
 if(view.className!=='workbench')return null;
 const opened=new Set();
 for(const group of view.querySelectorAll('.chapter-group[open]'))opened.add('chapter:'+group.dataset.chapter);
 for(const fold of view.querySelectorAll('.segment details[open]')){
  opened.add(fold.closest('.segment').dataset.id+(fold.matches('.segment-warnings')?':issues':':counts'));
 }
 const film=view.querySelector('#project-preview video');
 const reader=view.querySelector('.script-paper'),chat=view.querySelector('.chat-input textarea');
 return {
  script:reader?.scrollTop,side:view.querySelector('.script-studio')?.dataset.side,
  cursor:chat&&document.activeElement===chat?[chat.selectionStart,chat.selectionEnd]:null,
  id:view.dataset.project,mode:view.dataset.mode,opened,
  options:view.querySelector('.project-options')?.open,olderJobs:view.querySelector('.older-jobs')?.open,
  planScroll:view.querySelector('.duration-plan[open] .plan-list')?.scrollTop,
  boardLeft:view.querySelector('.board')?.scrollLeft,
  film:film?.getAttribute('src'),time:film?.currentTime,
  reviewFolds:Array.from(view.querySelectorAll('.review-tools details[open]'),node=>node.querySelector('summary')?.textContent)
 };
}
function restoreBoardState(p,state){
 const same=state?.id===p.id;
 const board=view.querySelector('.board');
 if(board){
  const first=board.querySelector('.segment');
  if(same&&state.boardLeft!=null)board.scrollLeft=state.boardLeft;
  else if(first)board.scrollLeft=first.closest('.column').offsetLeft-board.offsetLeft-10;
 }
 if(!same)return;
 const studio=view.querySelector('.script-studio');
 if(studio&&projectTab==='script'){
  if(state.side) setStudioSide(studio,state.side);
  const reader=studio.querySelector('.script-paper'),input=studio.querySelector('.chat-input textarea');
  if(reader&&state.script!=null)reader.scrollTop=state.script;
  if(input&&state.cursor){input.focus({preventScroll:true});input.setSelectionRange(...state.cursor)}
 }
 if(state.options)view.querySelector('.project-options').open=true;
 const planList=view.querySelector('.plan-list');
 if(planList&&state.planScroll!=null){
  planList.closest('details').open=true;
  planList.scrollTop=state.planScroll;
 }
 const older=view.querySelector('.older-jobs');
 if(older&&state.olderJobs)older.open=true;
 for(const group of view.querySelectorAll('.chapter-group')){
  if(state.opened.has('chapter:'+group.dataset.chapter))group.open=true;
 }
 for(const fold of view.querySelectorAll('.segment details')){
  if(state.opened.has(fold.closest('.segment').dataset.id+(fold.matches('.segment-warnings')?':issues':':counts')))fold.open=true;
 }
 const film=view.querySelector('#project-preview video');
 if(!film||film.getAttribute('src')!==state.film)return;
 if(state.time&&film.paused&&!film.currentTime)film.currentTime=state.time;
 for(const fold of view.querySelectorAll('.review-tools details')){
  if(state.reviewFolds.includes(fold.querySelector('summary')?.textContent))fold.open=true;
 }
}

function automationHint(p){
 if(productionLabel(p)!=='等待开启自动制作')return '';
 if(appConfig?.engine_compatibility?.compatible===false)return '<p class="segment-hint">引擎不可用，请检查本地服务。</p>';
 return '<p class="segment-hint" role="status">项目已解除暂停。请在右上角打开「自动制作」，工作台才会领取任务。</p>';
}

function renderProject(saved=readBoardState()){
 const p=project,current=currentCodexJob(p.jobs);
 const messages=[runProgress(p),draftConflictNotice(p),handoffAlertsHTML(p),syncAlertsHTML(p),holdAlertsHTML(p),projectWarningsHTML(p)].join('').trim();
 const progress=boardProgress(p);
 const working=current?`<button type="button" class="live-status" data-codex-log="${e(current?.id)}">
  ${icon('log')} <b>Codex ${current?.state==='running'?'进行中':current?.state==='queued'?'已排队':'状态待核实'}</b>
  <span>${e(logJobDetail(current)||'查看运行记录')}</span> ${icon('chevron-right',16)}</button>`:'';
 const nextScript=scriptNextStep(p);
 const awaitingScript=p.events.some(x=>x.kind==='script_confirmed'&&x.state==='pending');
 const overviewHint=current?working:nextScript?'':automationHint(p)||(awaitingScript?'':
  p.progress?.waiting&&(!p.release_review||!p.progress.waiting.includes(p.release_review.label))&&!p.single_run?.terminal?`<button class="live-status" data-tab="activity">${icon('clock')}<span>${e(p.progress.waiting)}</span>${icon('chevron-right',16)}</button>`:'');
 view.className='workbench';
 view.dataset.mode=segmentMode;
 view.dataset.project=p.id;
 crumb.innerHTML=`<button id="crumb-home">项目库</button> ${icon('chevron-right',14)} <span>${e(p.name)}</span>`;
 document.querySelector('#crumb-home').onclick=home;
 setProjectHTML([
  projectHeaderHTML(p,current),
  messages?`<div class="wide alerts">${messages}</div>`:'',
  `<div data-pane="overview">${nextScript}${overviewHint}${nextScript&&!p.segments.length?'':segmentBoardHTML(p)}</div>`,projectPreviewHTML(p),
  scriptPane(p),mediaPane(p),
  `<div data-pane="activity" class="wide stack activity">${progress}${codexJobsHTML(p,current)}${recentActivityHTML(p)}</div>`
 ].join(''));
 view.querySelectorAll('button[data-tab]').forEach(b=>b.onclick=()=>selectProjectTab(b.dataset.tab));
 selectProjectTab(projectTab,false);
 wireProjectActions(p,current);
 restoreBoardState(p,saved);
}
