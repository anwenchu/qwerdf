// Shot status, segment cards and local rollback.

function elapsedSince(value){
 if(!value)return '';
 const start=Date.parse(value),seconds=Math.floor((Date.now()-start)/1000);
 if(!Number.isFinite(start)||seconds<0)return '';
 const hours=Math.floor(seconds/3600),minutes=Math.floor(seconds%3600/60),rest=seconds%60;
 return (hours?hours+'小时':'')+(minutes?minutes+'分':'')+rest+'秒';
}
function shotStatus(p,shot){
 const seg=p.segments.find(s=>s.id===shot.segment_id),jobs=p.jobs.filter(j=>j.shot_id===shot.id),assets=p.assets.filter(a=>a.shot_id===shot.id);
 const activeVideos=jobs.filter(j=>['video','video_retake'].includes(j.kind)&&['unknown','submitting','submitted','running'].includes(j.state));
 const active=activeVideos.find(j=>seg&&j.segment_version===seg.version&&j.script_id===seg.script_id),oldActive=activeVideos.find(j=>j!==active);
 const videoStatus=(job,old)=>{const elapsed=elapsedSince(job.submission_started_at);const detail=job.detail&&!job.detail.trim().startsWith('{')?' · '+job.detail:'';return (old?'旧版本 · ':'')+({unknown:'视频状态不明',submitting:'正在提交视频',submitted:'视频等待生成',running:'视频生成中'}[job.state])+detail+(elapsed?' · 提交准备开始于 '+elapsed+'前':'')};
 if(active)return videoStatus(active,false);
 const currentJobs=jobs.filter(j=>seg&&j.segment_version===seg.version&&j.script_id===seg.script_id&&
  ['queued','running','failed','unknown'].includes(j.state)&&
  !(j.state==='failed'&&['video','video_retake'].includes(j.kind)&&supersededFailure(p,j)));
 const current=['unknown','running','queued','failed'].map(state=>currentJobs.find(j=>j.state===state)).find(Boolean);
 if(current){
  const name=({video:'视频',video_retake:'视频重做',art:'美术',director:'分镜',script:'剧本',review:'审查',edit:'剪辑'}[current.kind]||'任务');
  const state=({queued:'排队中',running:'进行中',failed:'失败',unknown:'状态不明'}[current.state]);
  let detail=current.detail&&!current.detail.trim().startsWith('{')?' · '+current.detail:'';
  if(current.detail?.trim().startsWith('{')){try{const info=JSON.parse(current.detail);if(info.blocked_reason)detail=' · 未提交：'+info.blocked_reason}catch{}}
  if(current.state==='queued'&&['video','video_retake'].includes(current.kind)){
   const dispatch=(p.events||[]).find(event=>event.id==='video-dispatch-'+current.id);
   const label=({pending:'等待后台提交',claimed:'正在准备提交',failed:'提交前检查未通过',unknown:'提交状态待核实',conflict:'队列记录损坏待核对'}[dispatch?.state]||'任务已创建，尚未请求提交');
   return name+label+detail;
  }
  return name+state+detail;
 }
 const review=p.reviews.find(r=>r.shot_id===shot.id&&seg&&r.segment_version===seg.version&&r.script_id===seg.script_id&&r.stage===seg.stage);
 if(review&&review.verdict==='fail')return '审查未通过'+(review.visual_evidence?' · 已记录附图凭据':'')+' · '+review.evidence;
 if(review&&review.verdict==='uninspected')return '待检查'+(review.visual_evidence?' · 已记录附图凭据':'')+(review.evidence?' · '+review.evidence:'');
 const currentAssets=assets.filter(a=>currentSegmentAsset(p,seg,a));
 const video=currentAssets.find(a=>a.kind==='video'&&['candidate','selected'].includes(a.state)&&assetAvailable(a));
 if(video)return '视频已生成 · '+({pass:'已通过',fail:'未通过',uninspected:'待检查'}[video.review]||'待检查');
 if(currentAssets.some(a=>['image','video'].includes(a.kind)&&['candidate','selected','原有绑定'].includes(a.state)&&a.file_present===false))return '素材文件缺失 · 需核对';
 if(currentAssets.some(a=>['image','video'].includes(a.kind)&&['candidate','selected','原有绑定'].includes(a.state)&&a.file_present===null))return '素材文件状态无法核实';
 if(currentAssets.some(a=>a.kind==='image'&&a.bound===false&&assetAvailable(a))&&!currentAssets.some(a=>a.kind==='image'&&a.bound))return '图片已登记 · 尚未绑定首帧';
 if(currentAssets.some(a=>a.kind==='image'&&['candidate','selected','原有绑定'].includes(a.state)&&assetAvailable(a)))return p.legacy?'已有历史首帧 · 待核对':'首帧已登记 · 待检查';
 if(oldActive)return videoStatus(oldActive,true);
 if(assets.some(a=>!currentSegmentAsset(p,seg,a)||['needs_review','historical'].includes(a.state)))return '历史素材待核对';
 return p.legacy?(shot.status||'待核对'):'待处理 · '+(seg?.stage||'未分段');
}
function videoReviewHistory(p,shot){
 const reviews=(p.reviews||[]).filter(r=>r.shot_id===shot.id&&r.stage==='视频').slice(0,5);
 if(!reviews.length)return '';
 return `<details class="history-group"><summary>查看视频检查记录（最近 ${reviews.length} 条）</summary>${reviews.map(r=>`<p><b>段落版本 ${e(r.segment_version)} · ${e(({pass:'已通过',fail:'未通过',uninspected:'待检查'}[r.verdict]||r.verdict))}${r.video_sample_evidence?' · 记录时已核对抽样来源':''}</b><br>${e(r.evidence||'无说明')}</p>`).join('')}<p>记录对应检查时的版本；素材或设定变化后需重新核对。</p></details>`;
}

function segmentStatus(p,seg){
 const jobs=p.jobs.filter(j=>j.segment_id===seg.id&&j.segment_version===seg.version&&j.script_id===seg.script_id).filter(j=>{
  if(j.state!=='failed'||!['video','video_retake'].includes(j.kind))return true;
  return !supersededFailure(p,j);
 });
 const parts=[];
 if(seg.storyboard_review_stale)parts.push(seg.storyboard_review_reason||'分镜待复审');
 else if(p.legacy||seg.status==='blocked'||seg.status==='待检查')parts.push(statusLabel(seg.status));
 if(seg.frame_readiness_issue)parts.push(seg.frame_readiness_issue);
 const repairQueued=(p.events||[]).some(event=>{
  if(event.kind!=='local_continuation'||event.state!=='pending')return false;
  try{const x=JSON.parse(event.payload||'{}');return x.reason==='阶段审查未通过'&&(x.segment_ids||[]).includes(seg.id)}catch{return false}
 });
 if(repairQueued)parts.push('等待 Codex 修复审查问题');
 const targeted=(p.events||[]).find(event=>{
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))return false;
  try{const x=JSON.parse(event.payload||'{}');return x.reason==='仅继续未阻断段落'&&x.script_id===p.script_id&&Array.isArray(x.segment_ids)&&x.segment_ids.includes(seg.id)}catch{return false}
 });
 const partialVideoWait=seg.stage==='视频'&&['视频价格待核实，其他工作可继续','视频重做预算不足，其他工作可继续'].includes(seg.issue);
 if(targeted&&(seg.status!=='blocked'||partialVideoWait)&&['剧本','分镜','首帧','视频','剪辑'].includes(seg.stage)){
  const parent=(p.jobs||[]).find(j=>j.kind==='codex'&&['queued','running','unknown'].includes(j.state)&&
   (j.request_key==='local:'+targeted.id||j.request_key?.startsWith('local:'+targeted.id+':retry:')));
  if(targeted.state==='claimed'&&parent)parts.push(parent.state==='unknown'?'Codex 任务待核实':'Codex 已领取，等待段落进度');
  else if(targeted.state==='pending')parts.push(p.paused?'项目已暂停，段落等待继续':p.automation_enabled===false?'自动制作未启用，段落等待继续':'等待 Codex 继续此段');
 }
 const candidateIssues=(p.events||[]).filter(event=>{
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))return false;
  try{const x=JSON.parse(event.payload||'{}');return x.reason==='首帧候选无法观察'&&x.candidate?.segment_id===seg.id&&x.candidate?.version===seg.version&&x.candidate?.script_id===seg.script_id}catch{return false}
 });
 if(candidateIssues.length)parts.push(`首帧候选待排查 ${candidateIssues.length} 个`);
 const missingCandidates=(p.frame_candidates||[]).filter(c=>c.segment_id===seg.id&&c.version===seg.version&&c.script_id===seg.script_id&&c.file_present===false).length;
 const unknownCandidates=(p.frame_candidates||[]).filter(c=>c.segment_id===seg.id&&c.version===seg.version&&c.script_id===seg.script_id&&c.file_present===null).length;
 if(missingCandidates)parts.push(`首帧候选文件缺失 ${missingCandidates} 个`);
 if(unknownCandidates)parts.push(`首帧候选文件待核实 ${unknownCandidates} 个`);
 const importConflicts=(p.events||[]).filter(event=>{if(!isolatedImportConflict(event))return false;try{const r=JSON.parse(event.payload).request;return r.segment_id===seg.id&&r.version===seg.version&&r.script_id===seg.script_id}catch{return false}}).length;
 if(importConflicts)parts.push(`图片导入待核对 ${importConflicts} 个`);
 const videoJob=j=>['video','video_retake'].includes(j.kind);
 for(const [match,label] of [
  [j=>j.state==='unknown','状态待核实'],[j=>j.state==='failed','任务失败'],
  [j=>videoJob(j)&&j.state==='submitting','视频提交中'],
  [j=>videoJob(j)&&['submitted','running'].includes(j.state),'视频已提交或生成中'],
  [j=>!videoJob(j)&&['submitting','submitted','running'].includes(j.state),'进行中'],
  [j=>j.state==='queued','排队中']]){
  const count=jobs.filter(match).length;if(count)parts.push(`${label} ${count} 个`);
 }
 const observations=(p.visual_requests||[]).filter(x=>x.request?.segment_id===seg.id&&x.request?.version===seg.version&&x.request?.script_id===seg.script_id);
 for(const [state,label] of [['running','图片观察进行中'],['failed','图片观察失败'],['unknown','图片观察结果待核实']]){
  const count=observations.filter(x=>x.state===state).length;if(count)parts.push(`${label} ${count} 个`);
 }
 return parts.join(' · ')||statusLabel(seg.status);
}
function currentFrameCandidateCount(p,seg){
 const shotIds=new Set((p.shots||[]).filter(shot=>shot.segment_id===seg.id).map(shot=>shot.id));
 return new Set((p.frame_candidates||[]).filter(c=>c.segment_id===seg.id&&(c.current_binding||c.version===seg.version)&&
  c.script_id===seg.script_id&&shotIds.has(c.shot_id)).map(c=>c.shot_id)).size;
}
function oldVersionWork(p,seg){
 const old=p.jobs.filter(j=>j.segment_id===seg.id&&(j.segment_version!==seg.version||j.script_id!==seg.script_id)&&['unknown','submitting','submitted','running'].includes(j.state));
 if(!old.length)return '';
 const video=old.filter(j=>['video','video_retake'].includes(j.kind)).length;
 const unknown=old.filter(j=>j.state==='unknown').length;
 return `旧版本仍有 ${old.length} 个任务在处理或待核实`+(video?`（其中视频 ${video} 个）`:'')+(unknown?`，${unknown} 个状态不明`:'');
}
function segmentWork(p,seg,limit=3){
 const jobs=p.jobs.filter(j=>j.segment_id===seg.id&&j.segment_version===seg.version&&j.script_id===seg.script_id&&j.state==='running'&&['script','director','art','review'].includes(j.kind));
 if(!jobs.length)return '';
 const lines=jobs.slice(0,limit).map(job=>{
  const name=({script:'剧本',director:'分镜',art:'美术',review:'审查'})[job.kind];
  const detail=job.detail&&!job.detail.trim().startsWith('{')?job.detail.trim().slice(0,120):'';
  return name+'进行中'+(detail?' · '+detail:'');
 });
 if(jobs.length>limit)lines.push(`另有 ${jobs.length-limit} 项进行中`);
 return lines.join('；');
}
function renderSegmentCodexProgress(p,seg){
 const panel=document.querySelector('#segment-codex-progress');if(!panel)return;
 const jobs=p.jobs.filter(j=>j.segment_id===seg.id&&j.segment_version===seg.version&&j.script_id===seg.script_id&&
  ['script','director','art','review'].includes(j.kind)&&/^progress:j[0-9a-f]{32}:/.test(j.request_key||'')).slice(0,8);
 const parents=p.jobs.filter(j=>j.kind==='codex');
 const signature=JSON.stringify([jobs,parents.map(j=>[j.id,j.state])]);
 if(panel.dataset.signature===signature)return;panel.dataset.signature=signature;
 panel.hidden=!jobs.length;if(!jobs.length){panel.innerHTML='';return}
 const names={script:'剧本',director:'分镜',art:'美术',review:'审查'};
 const states={queued:'排队中',running:'进行中',unknown:'结果待核实',completed:'已结束',failed:'失败',cancelled:'已取消'};
 panel.innerHTML=`<div class="panel-title"><h2>本段 Codex 工作记录</h2><span class="muted">最近 ${jobs.length} 项</span></div><p class="muted">仅显示 Codex 已登记的工作；更新时间不是完成时间，也不代表审查通过。</p>${jobs.map(job=>{
  const parentId=/^progress:(j[0-9a-f]{32}):/.exec(job.request_key)[1];
  const parent=parents.find(j=>j.id===parentId);
  const shot=p.shots.find(x=>x.id===job.shot_id);
  return `<div class="shot"><span>${e(names[job.kind])}${shot?' · '+e(shot.engine_id||shot.title):''} · ${e(states[job.state]||job.state)}<br><span class="muted">${e(job.detail||'暂无工作说明')} · 更新 ${e(date(job.updated))}</span></span>${parent?`<button class="button secondary" data-segment-log="${e(parent.id)}">查看 Codex 过程</button>`:''}</div>`;
 }).join('')}`;
 panel.querySelectorAll('[data-segment-log]').forEach(button=>button.onclick=()=>showCodexLog(p.id,button.dataset.segmentLog));
}
function renderUncertainArt(p,seg){
 const panel=document.querySelector('#uncertain-art');if(!panel)return;
 const jobs=p.jobs.filter(j=>j.kind==='art'&&j.state==='unknown'&&j.segment_id===seg.id);
 const signature=JSON.stringify([jobs,seg.version,seg.script_id,p.shots.filter(x=>x.segment_id===seg.id),p.jobs.filter(j=>j.kind==='codex').map(j=>j.id)]);
 if(panel.dataset.signature===signature)return;panel.dataset.signature=signature;
 panel.hidden=!jobs.length;if(!jobs.length){panel.innerHTML='';return}
 panel.innerHTML=`<div class="panel-title"><h2>待核实的美术任务</h2></div><p class="muted">任务中断不代表图片已生成。核对记录和已有素材后，再决定是否重新生成。</p>${jobs.map(j=>{const shot=p.shots.find(x=>x.id===j.shot_id),old=j.segment_version!==seg.version||j.script_id!==seg.script_id;const match=/^progress:(j[0-9a-f]{32}):/.exec(j.request_key||''),parent=match&&p.jobs.find(x=>x.id===match[1]&&x.kind==='codex');return `<div class="shot"><span>${e(shot?.engine_id||'段落美术')} · ${old?'旧版本':'当前版本'} · 版本 ${e(j.segment_version)}<br><span class="muted">${e(j.detail||'工作结果待核实')}</span></span>${parent?`<button class="button secondary" data-art-log="${e(parent.id)}">查看 Codex 记录</button>`:''}</div>`}).join('')}`;
 panel.querySelectorAll('[data-art-log]').forEach(button=>button.onclick=()=>showCodexLog(p.id,button.dataset.artLog));
}
function supersededFailure(p,job){
 const segment=p.segments.find(s=>s.id===job.segment_id);
 if(segment&&(job.segment_version!==segment.version||job.script_id!==segment.script_id))return true;
 const index=p.jobs.findIndex(x=>x.id===job.id);
 return index>=0&&p.jobs.slice(0,index).some(x=>x.shot_id===job.shot_id&&['video','video_retake'].includes(x.kind)&&x.state==='completed'&&x.segment_version===job.segment_version&&x.script_id===job.script_id);
}
function videoJobSignature(p,segmentId){
 return JSON.stringify(p.jobs.filter(j=>j.segment_id===segmentId&&['video','video_retake'].includes(j.kind)).map(j=>[j.id,j.state,j.detail]));
}

function timelinePending(p,segment){return p.events.some(event=>{if(event.kind!=='timeline_sync_pending'||event.state!=='pending')return false;try{const ids=JSON.parse(event.payload||'{}').segment_ids;return !Array.isArray(ids)||!ids.length||ids.includes(segment.id)}catch(_){return true}})}

function segmentCard(p,s){
 const shots=p.shots.filter(x=>x.segment_id===s.id);
 // New service responses carry canonical counts. Retain support for older local services.
 const count=kind=>shots.filter(x=>p.assets.some(a=>a.shot_id===x.id&&a.kind===kind&&assetAvailable(a)&&
  currentSegmentAsset(p,s,a)&&(p.legacy||['candidate','selected'].includes(a.state)))).length;
 const frames=s.media?.images??count('image'),videos=s.media?.videos??count('video');
 const old=kind=>shots.filter(x=>p.assets.some(a=>a.shot_id===x.id&&a.kind===kind&&['needs_review','historical'].includes(a.state))).length;
 const historic=!p.legacy&&p.engine_dir==='.'?` · 待核对旧首帧 ${old('image')} · 旧视频 ${old('video')}`:'';
 const missing=missingAssetStatus(p,s),work=segmentWork(p,s),earlier=oldVersionWork(p,s);
 return `<article class="segment" draggable="${!rollbackReason(p)&&s.stage!==stages[0]}" data-id="${e(s.id)}">
  <small>段落 ${e(String(s.position).padStart(2,'0'))}　·　${e(s.start)}–${e(s.end)} 秒</small><h3>${e(s.title)}</h3>
  <p>${e(segmentStatus(p,s))} · 已登记首帧候选 ${currentFrameCandidateCount(p,s)}/${shots.length} · ${s.media?.registered_images!=null?`已登记镜头图 ${e(s.media.registered_images)}/${shots.length} · `:''}已绑定首帧 ${e(frames)}/${shots.length}${s.media?.reviewed_images!=null?` · 已审首帧 ${e(s.media.reviewed_images)}/${shots.length} · ${e(s.media.generation_check)}`:''} · ${p.legacy?'历史视频':'视频'} ${e(videos)}/${shots.length}${historic}</p>
  ${missing?`<p class="warn">${e(missing)}</p>`:''}${work?`<p class="work">${e(work)}</p>`:''}${earlier?`<p class="warn">${e(earlier)}</p>`:''}
  ${timelinePending(p,s)?'<p class="warn">⚠ 等待同步引擎分镜</p>':''}${s.issue?`<p class="warn">⚠ ${e(s.issue)}</p>`:''}</article>`;
}

function segmentBoardHTML(p){
 const columns=stages.map(stage=>{
  const matches=p.segments.filter(s=>s.stage===stage);
  return `<div class="column" data-stage="${stage}">
   <div class="column-head">${stage}<span class="count">${matches.length}</span></div>
   ${matches.map(s=>segmentCard(p,s)).join('')}
  </div>`;
 }).join('');
 return `<div class="section-heading">
  <div>
  <p class="eyebrow">STORYBOARD</p>
  <h2>段落进度</h2>
  </div>
  <span>${e(rollbackReason(p)||'拖动卡片回到之前的阶段 · 向后自动推进')}</span>
  </div>
  ${p.segments.length?`<div class="board">${columns}</div>`:`<div class="empty"><b>还没有段落</b><p>剧本确认后，Codex 将根据故事拆分段落和镜头。</p>
  </div>`}`;
}

function wireSegmentCards(p){
 document.querySelectorAll('.segment').forEach(x=>{
  x.onclick=()=>openSegment(x.dataset.id);
  x.ondragstart=ev=>{if(rollbackReason(p)||x.draggable===false){ev.preventDefault();return}busy=true;ev.dataTransfer.setData('text/plain',x.dataset.id)};
  x.ondragend=()=>{busy=false;
 document.querySelectorAll('.column').forEach(y=>y.classList.remove('dragover'))}});
 document.querySelectorAll('.column').forEach(x=>{
  x.ondragover=ev=>{ev.preventDefault();
  x.classList.add('dragover')};
  x.ondragleave=()=>x.classList.remove('dragover');
  x.ondrop=ev=>{ev.preventDefault();
  x.classList.remove('dragover');busy=false;rollback(ev.dataTransfer.getData('text/plain'),x.dataset.stage)}})
}

function rollback(id,target,savedNote=''){
 const s=project.segments.find(x=>x.id===id);
 if(!s)return;
 const reason=rollbackReason(project);
 if(reason){toast(reason);return}if(stages.indexOf(target)>=stages.indexOf(s.stage)){toast('只能回退到之前的阶段');return}
 const active=project.jobs.some(j=>j.segment_id===id&&['video','video_retake'].includes(j.kind)&&['submitting','submitted','running','unknown'].includes(j.state));showModal(`<h2>回退到${e(target)}</h2>
  <p>段落 ${s.position} · ${e(s.title)}。现有素材会保留，Codex 将重新检查受影响的内容。</p>${active?'<div class="issue">视频已提交、正在提交或状态不明，无法保证撤回；可能继续生成并产生费用。确认后才回退。</div>':''}<label>给 Codex 的修改意见（选填）</label>
  <textarea id="note" placeholder="留空时，Codex 将自行检查并修复">${e(savedNote)}</textarea>
  <div class="modal-actions">
  <button class="button secondary" type="button" data-cancel>取消</button>
  <button class="button" data-submit>${active?'确认回退':'回退'}</button></div>`,async()=>{
  const note=document.querySelector('#note').value;
  try{
   await api(`/api/projects/${project.id}/segments/${id}/rollback`,{stage:target,version:s.version,note,confirm:active});
   await openProject(project.id)
  }catch(err){
   if(!active&&err.message.includes('视频正在生成')){project=await api(`/api/projects/${project.id}`);renderProject();modal.close();rollback(id,target,note);return false}
   throw err
  }
 });
}
