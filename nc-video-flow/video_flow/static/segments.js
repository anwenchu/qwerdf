// Shot status, segment cards and local rollback.

function elapsedSince(value){
 if(!value)return '';
 const start=Date.parse(value),seconds=Math.floor((Date.now()-start)/1000);
 if(!Number.isFinite(start)||seconds<0)return '';
 const hours=Math.floor(seconds/3600),minutes=Math.floor(seconds%3600/60),rest=seconds%60;
 return (hours?hours+'小时':'')+(minutes?minutes+'分':'')+rest+'秒';
}
// A repair describes work in progress. Keep the previous verdict in the review log.
function segmentRepair(s){
 return s&&!s.paused?s.repair_status||'':'';
}
function shotRepair(s,id){
 return id&&s?.repair_shot_id===id?segmentRepair(s):'';
}

// Read the scheduler's decision. An absent source movie alone says nothing about failure.
const videoShotStates={
 ready:['就绪 · 待预检','active'],inflight:['排队或在途','active'],waiting:['等待前镜','neutral'],
 match:['待核对接动作','warn'],design:['待拍前设计审查','neutral'],blocked:['受阻','bad'],done:['已有原片','neutral']
};
function scheduledVideoShot(p,shot){
 return p.parallel?.video_shots?.find(item=>item.shot_id===shot.id&&item.segment_id===shot.segment_id);
}
function videoShotLabel(item){
 if(item.state==='waiting'&&item.previous)return '等待前镜 '+item.previous;
 if(item.state==='match'&&item.previous)return '待核对 '+item.previous+' 末帧与本镜首帧';
 return (videoShotStates[item.state]||['等待核对'])[0];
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
 const repair=shotRepair(seg,shot.id);
 if(repair&&(!current||(current.state!=='unknown'&&['art','review'].includes(current.kind))))return repair;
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
 if(review&&review.verdict!=='pass'&&assets.some(a=>a.take_info?.multiple)){
  return (review.verdict==='fail'?'本镜有未通过记录':'本镜有待检查记录')+' · 详情见审查记录';
 }
 if(review&&review.verdict==='fail')return '审查未通过'+(review.visual_evidence?' · 已记录附图凭据':'')+' · '+review.evidence;
 if(review&&review.verdict==='uninspected')return '待检查'+(review.visual_evidence?' · 已记录附图凭据':'')+(review.evidence?' · '+review.evidence:'');
 const currentAssets=assets.filter(a=>currentSegmentAsset(p,seg,a));
 const video=currentAssets.find(a=>a.take_info?.preferred)||currentAssets.find(a=>a.kind==='video'&&['candidate','selected'].includes(a.state)&&assetAvailable(a));
 if(video)return '视频已生成 · '+({pass:'已通过',fail:'未通过',uninspected:'待检查'}[video.review]||'待检查');
 if(currentAssets.some(a=>['image','video'].includes(a.kind)&&['candidate','selected','原有绑定'].includes(a.state)&&a.file_present===false))return '素材文件缺失 · 需核对';
 if(currentAssets.some(a=>['image','video'].includes(a.kind)&&['candidate','selected','原有绑定'].includes(a.state)&&a.file_present===null))return '素材文件状态无法核实';
 const scheduled=scheduledVideoShot(p,shot);
 if(scheduled)return oldActive?videoStatus(oldActive,true):videoShotLabel(scheduled);
 if(currentAssets.some(a=>a.kind==='image'&&a.bound===false&&assetAvailable(a))&&!currentAssets.some(a=>a.kind==='image'&&a.bound))return '图片已登记 · 尚未绑定首帧';
 // The video stage carries the approved image forward, but its review stays on the source version.
 const image=currentAssets.find(a=>a.kind==='image'&&a.bound&&a.usable);
 if(image&&!p.legacy&&seg?.media?.passed_images>0){
  const frame=(p.frame_candidates||[]).find(c=>c.current_binding&&c.shot_id===shot.id&&
   c.plan_id===image.plan_id&&c.candidate_id===image.candidate_id&&c.file_present);
  const approval=p.reviews.find(r=>r.stage==='首帧'&&r.shot_id===shot.id&&r.segment_id===seg.id&&
   r.script_id===seg.script_id&&r.segment_version===image.segment_version);
  if(frame?.sha256&&approval?.verdict==='pass'&&approval.visual_evidence?.image_sha256===frame.sha256)
   return '首帧复审通过';
 }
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

function segmentJobs(p,seg){
 return p.jobs.filter(j=>j.segment_id===seg.id&&j.segment_version===seg.version&&j.script_id===seg.script_id).filter(j=>{
  if(j.state!=='unknown'&&['art','review'].includes(j.kind)&&shotRepair(seg,j.shot_id))return false;
  if(j.state!=='failed'||!['video','video_retake'].includes(j.kind))return true;
  return !supersededFailure(p,j);
 });
}
function segmentStatus(p,seg,jobs=segmentJobs(p,seg)){
 const parts=seg.paused?['本段已暂停']:[];
 const repair=segmentRepair(seg);
 if(repair)parts.push(repair);
 if(seg.storyboard_review_stale)parts.push(seg.storyboard_review_reason||'分镜待复审');
 else if(!repair&&(p.legacy||seg.status==='blocked'||seg.status==='待检查'))parts.push(statusLabel(seg.status));
 if(seg.frame_readiness_issue)parts.push(seg.frame_readiness_issue);
 const rollbackPending=(p.events||[]).some(event=>{
  if(event.kind!=='rollback_requested'||event.state!=='pending')return false;
  try{const x=JSON.parse(event.payload);return x.segment_id===seg.id&&x.version===seg.version}catch{return false}
 });
 if(rollbackPending)parts.push('已回退到'+seg.stage+'，等待'+(rollbackWait(p,seg)||'重新审查'));
 const repairQueued=(p.events||[]).some(event=>{
  if(event.kind!=='local_continuation'||event.state!=='pending')return false;
  try{const x=JSON.parse(event.payload||'{}');return x.reason==='阶段审查未通过'&&(x.segment_ids||[]).includes(seg.id)}catch{return false}
 });
 if(repairQueued&&!seg.paused&&!repair)parts.push('等待 Codex 修复审查问题');
 const targeted=(p.events||[]).find(event=>{
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))return false;
  try{const x=JSON.parse(event.payload||'{}');return x.reason==='仅继续未阻断段落'&&x.script_id===p.script_id&&Array.isArray(x.segment_ids)&&x.segment_ids.includes(seg.id)}catch{return false}
 });
 const active=p.parallel?.active?.includes(seg.id);
 const waiting=p.parallel?.waiting?.includes(seg.id);
 if(active&&!jobs.some(job=>job.kind==='codex'&&['queued','running','unknown'].includes(job.state)))parts.push('本段制作中');
 if(!seg.paused&&!active&&waiting)parts.push(p.paused?'项目已暂停，段落等待继续':p.automation_enabled===false?'自动制作未启用，段落等待继续':'等待调度');
 if(!active&&!waiting&&!seg.paused&&!repair&&targeted&&seg.status!=='blocked'&&['剧本','分镜','首帧','视频','剪辑'].includes(seg.stage)){
  const parent=(p.jobs||[]).find(j=>j.kind==='codex'&&['queued','running','unknown'].includes(j.state)&&
   (j.request_key==='local:'+targeted.id||j.request_key?.startsWith('local:'+targeted.id+':retry:')));
  if(targeted.state==='claimed'&&parent)parts.push(parent.state==='unknown'?'Codex 任务待核实':'Codex 已领取，等待段落进度');
  else if(targeted.state==='pending')parts.push(p.paused?'项目已暂停，段落等待继续':p.automation_enabled===false?'自动制作未启用，段落等待继续':'等待 Codex 继续此段');
 }
 const candidateIssues=(p.events||[]).filter(event=>{
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))return false;
  try{const x=JSON.parse(event.payload||'{}');return x.reason==='首帧候选无法观察'&&x.candidate?.segment_id===seg.id&&x.candidate?.version===seg.version&&x.candidate?.script_id===seg.script_id&&!shotRepair(seg,x.candidate.shot_id)}catch{return false}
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
 const observations=(p.visual_requests||[]).filter(x=>x.request?.segment_id===seg.id&&x.request?.version===seg.version&&x.request?.script_id===seg.script_id&&
  (x.state==='unknown'||!shotRepair(seg,x.request.shot_id)));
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

let segmentMode=preference('segments','list')==='board'?'board':'list';

function shotReview(p,shot){
 const release=p.release_review;
 if(shot?.engine_id&&release?.failed?.includes(shot.engine_id))return {tone:'bad',label:'原片未通过'};
 if(shot?.engine_id&&release?.pending?.includes(shot.engine_id))return {tone:'warn',label:'原片待核验'};
 return null;
}

function shotSummary(p,shot){
 const status=shotStatus(p,shot);
 const scheduled=scheduledVideoShot(p,shot);
 if(scheduled&&status===videoShotLabel(scheduled))return {label:status,tone:videoShotStates[scheduled.state]?.[1]};
 // A previous cut's verdict must not obscure a pending submission or missing media.
 const review=status.startsWith('视频已生成')?shotReview(p,shot):null;
 return review||{label:status};
}

function shotClip(p,assetId){
 const a=p.assets.find(x=>x.id===assetId&&x.kind==='video');
 const shot=a&&p.shots.find(x=>x.id===a.shot_id);
 const s=shot&&p.segments.find(x=>x.id===shot.segment_id);
 if(!s||!detailCurrent(p,s,a)||!assetAvailable(a)||a.usable===false)return toast('原片已更新，请重新选择镜头');
 pauseOtherMedia();
 showModal(`<div class="panel-title"><h2>${e(detailShotName(shot))} · 视频原片</h2>
  <button type="button" class="square" aria-label="关闭" data-cancel>${icon('close')}</button></div>
  <video class="quick-preview" controls playsinline src="${e(assetURL(a,p.id))}"></video>
  <div class="clip-caption">${e(shot.title)}${a.take_info?' · '+e(takeLabel(a)):''}</div>
  <div class="modal-actions"><button class="button secondary" type="button" data-dismiss>关闭</button>
  <button type="button" class="button" data-submit>${a.take_info?.multiple?'对比选片':'镜头详情'} ${icon('arrow-right',15)}</button></div>`,
  ()=>openSegment(s.id,shot.id));
 const player=modalBody.querySelector('video');
 modal.addEventListener('close',()=>player.pause(),{once:true});
 player.play().catch(()=>{});
}

function shotGallery(p,s,shots=detailShots(p,s)){
 if(!shots.length)return '';
 const current=p.assets.filter(a=>a.shot_id&&a.usable!==false&&assetAvailable(a)&&detailCurrent(p,s,a));
 const tiles=shots.map(shot=>{
  const media=current.filter(a=>a.shot_id===shot.id);
  const image=media.find(a=>a.kind==='image'),videos=media.filter(a=>a.kind==='video');
  const video=videos.find(a=>a.take_info?.preferred)||(shot.chosen_asset?null:videos[0]);
  const options=videos.filter(a=>a.take_info);
  const name=detailShotName(shot),{label,tone:reviewTone}=shotSummary(p,shot);
  const tone=reviewTone||(/未通过|失败|缺失/.test(label)?'bad':/待检查|待核实|状态不明|等待新图复审/.test(label)?'warn':
    /进行中|生成中|排队中|修复中|复审中|正在复审/.test(label)?'active':video&&video.review==='pass'?'good':'');
  const caption=[name,shot.title,label].filter(Boolean).join(' · ');
  return `<div class="tile-wrap">
   <button type="button" class="shot-tile" data-open-shot="${e(shot.id)}" data-segment="${e(s.id)}" title="${e(caption)}" aria-label="镜头详情 · ${e(caption)}">
    <span class="tile-still">${image?`<img loading="lazy" draggable="false" src="${e(assetURL(image,p.id))}" alt="">`:icon(video?'video':'image',26)}
     <span class="tile-code">${e(name)}</span>${options.length>1||shot.chosen_asset?`<span class="tile-choice">${shot.chosen_asset?(video?'已选片':'重新选片'):'选片 · '+options.length+' 条'}</span>`:''}</span>
    <b>${e(shot.title||name)}</b><span class="tile-state ${tone}">${e(label)}</span>
   </button>
   ${video?`<button type="button" class="tile-play" data-play-clip="${e(video.id)}" title="播放 ${e(name)} 原片" aria-label="播放 ${e(name)} 原片">${icon('play',15)}</button>`:''}
  </div>`;
 });
 return `<div class="shot-gallery" data-count="${tiles.length}">${tiles.join('')}</div>`;
}

function segmentSteps(s){
 const index=stages.indexOf(s.stage);
 return `<ol class="segment-steps" aria-label="制作进度，审查结果见镜头状态">${stages.map((stage,i)=>
  `<li class="${i<index?'past':i===index?'now':''}"${i===index?' aria-current="step"':''}><span></span>${stage}</li>`
 ).join('')}</ol>`;
}

function segmentCounts(p,s){
 const shots=detailShots(p,s);
 // New service responses carry canonical counts. Retain support for older local services.
 const count=kind=>shots.filter(x=>p.assets.some(a=>a.shot_id===x.id&&a.kind===kind&&a.usable!==false&&a.bound!==false&&assetAvailable(a)&&
  currentSegmentAsset(p,s,a)&&(p.legacy||['candidate','selected'].includes(a.state)))).length;
 return {shots,frames:s.media?.images??count('image'),videos:s.media?.videos??count('video'),jobs:segmentJobs(p,s)};
}
function rollbackControl(p,s,detail=false){
 const previous=stages.slice(0,Math.max(0,stages.indexOf(s.stage))).reverse();
 if(rollbackReason(p)||!previous.length)return '';
 return `<label class="segment-rollback${detail?' button secondary':''}">${icon('back',14)} 回退修改 ${icon('chevron-down',12)}
  <select data-rollback="${e(s.id)}" aria-label="第 ${e(String(s.position).padStart(2,'0'))} 段回退修改，选择更早的阶段">
   <option disabled selected value="">回退到</option>
   ${previous.map(stage=>`<option value="${stage}">${stage}</option>`).join('')}
  </select></label>`;
}
function rollbackWait(p,s){
 return [s?.paused?'继续本段':'',p.state==='讨论'?'采纳剧本':'',p.paused?'继续项目':'',p.automation_enabled===false?'开启自动制作':''].filter(Boolean).join('、');
}
function chooseRollback(event){
 const select=event.target,target=select.value;
 select.selectedIndex=0;
 rollback(select.dataset.rollback,target);
}
function segmentTime(p,s){
 if(!p.api_seconds)return s.start+'–'+s.end+' 秒';
 if(!plannedShots(p)&&!p.shots.length)return '待分镜估时';
 return (plannedShots(p)?'预剪 ':'原计划 ')+cutSeconds(s.start)+'–'+cutSeconds(s.end)+' 秒';
}
function segmentDurationPlan(p,s){
 return p.duration_plan?.segments.find(row=>row.id===s.id);
}
function planTiming(plan){
 return `原片计划 ${plan.count} 条 · ${cutSeconds(plan.total_seconds)} 秒`;
}
function planRowsHTML(p,plan){
 return `<ol class="clip-plan">${plan.clips.map(clip=>`<li>
  <div><b>${e(clip.id)}</b> ${e(clip.paper_range)} ${e(clip.title)}</div>
  <span>${e(shotCutText(p,clip))}</span>
  ${clip.reason?`<p>${e(clip.reason)}</p>`:''}
 </li>`).join('')}</ol>`;
}
function durationPlanHTML(p){
 const plan=p.duration_plan;
 if(!plan)return p.duration_mode==='dynamic'&&plannedShots(p)?
  '<p class="segment-hint">待规划原片时长。</p>':'';
 const partial=plan.segments.length<p.segments.length;
 const basis=plan.source==='plan'?'规划稿':'按已登记分镜';
 const lengths=plan.segments.flatMap(row=>row.clips.map(clip=>clip.seconds));
 const min=Math.min(...lengths),max=Math.max(...lengths);
 const range=min<max?` · 每条 ${min}–${max} 秒`:'';
 const groups=p.segments.map(s=>{
  const row=segmentDurationPlan(p,s);
  if(!row)return '';
  return `<section><button class="text-btn" type="button" data-open-plan="${e(s.id)}">
   ${e(String(s.position).padStart(2,'0'))} · ${e(s.title)} ${icon('chevron-right',14)}</button>
   <span class="muted">${e(planTiming(row))}</span>${planRowsHTML(p,row)}</section>`;
 }).join('');
 const baseline=!partial&&plan.baseline_seconds!=null?
  `<span>原方案 ${cutSeconds(plan.baseline_seconds)} 秒</span>`:'';
 return `<details class="duration-plan">
  <summary>
   <span><b>${partial?'部分原片计划':'原片计划'} · ${e(plan.count)} 条</b>
    <span>${basis}${partial?` · ${plan.segments.length}/${p.segments.length} 段`:''}${range}</span></span>
   <span><span>计划生成 ${cutSeconds(plan.total_seconds)} 秒</span><span>剪入 ${cutSeconds(plan.kept_seconds)} 秒</span>
    <span>剪辑余量 ${cutSeconds(plan.total_seconds-plan.kept_seconds)} 秒</span>${baseline}</span>
   ${icon('chevron-down',17)}
  </summary>
  <div class="plan-list" tabindex="0" role="region" aria-label="逐条时长与剪点">
   <p class="muted">每条的剪点从该条起点计算。</p>${groups}
  </div>
 </details>`;
}
// Clip selection is local to this project. Pausing a segment never changes its editorial state.
const cutSelection=new Map();
function segmentTools(p,s){
 return !p.legacy&&!p.single_run&&Number.isInteger(p.version)&&s&&[0,1,false,true].includes(s.paused);
}
function selectedForCut(p){
 const valid=p.segments.filter(s=>s.cut_ready&&cutSelection.has(s.id)&&cutSelection.get(s.id)===s.version);
 const ids=new Set(valid.map(s=>s.id));
 for(const id of cutSelection.keys())if(!ids.has(id))cutSelection.delete(id);
 return valid.sort((a,b)=>a.position-b.position);
}
function segmentControls(p,s){
 if(!segmentTools(p,s))return '';
 const label=s.paused?'继续本段':'暂停本段';
 const reason=s.cut_ready?'按片序合成勾选段落':s.cut_reason||'待本段视频齐备';
 return `<div class="segment-controls">
   <button type="button" data-toggle-segment="${e(s.id)}" aria-label="${label}，第 ${e(s.position)} 段">
    ${icon(s.paused?'play':'pause',14)} ${label}</button>
   <label title="${e(reason)}"><input type="checkbox" data-cut-segment="${e(s.id)}"
    aria-label="第 ${e(s.position)} 段加入剪片${s.cut_ready?'':'，'+e(reason)}"
    ${s.cut_ready?(cutSelection.get(s.id)===s.version?'checked':''):'disabled'}>加入剪片</label>
 </div>`;
}
function segmentScopeHTML(p){
 if(!segmentTools(p,p.segments[0]))return '';
 const active=p.segments.filter(s=>!s.paused),paused=p.segments.length-active.length;
 if(!paused)return '';
 const label=!active.length?'全部段落已暂停':active.length<=12?'允许制作第 '+active.map(s=>s.position).join('、')+' 段':
  '允许制作 '+active.length+' / '+p.segments.length+' 段';
 const wait=p.paused||p.state==='讨论'?rollbackWait(p):'';
 return `<div class="segment-scope"><b>${e(label)}</b>　${paused} 段暂停，整片合剪暂缓。
  ${active.length&&wait?'开始制作还需'+e(wait)+'。':''}已提交的视频可能继续生成。</div>`;
}
function cutBarContent(p){
 const selected=selectedForCut(p);
 return `<span>${selected.length?'已选第 '+e(selected.map(s=>s.position).join('、'))+' 段':'勾选视频齐备的段落，按片序剪片'}</span>
  ${selected.length?'<button type="button" class="text-btn" data-clear-cut>清空</button>':''}
  ${p.segment_cut?'<button type="button" class="text-btn" data-last-cut>最近一次剪片</button>':''}
  <button type="button" class="button" data-make-cut ${selected.length?'':'disabled'}>${icon('film',15)} 剪片（${selected.length}）</button>`;
}
function cutBar(p){
 return segmentTools(p,p.segments[0])?`<div class="segment-cut-bar">${cutBarContent(p)}</div>`:'';
}
function wireSegmentControls(root){
 root.querySelectorAll('[data-toggle-segment]').forEach(button=>{
  button.onclick=()=>toggleSegment(button.dataset.toggleSegment);
 });
 root.querySelectorAll('[data-cut-segment]').forEach(input=>{
  input.onchange=()=>{
   const s=project.segments.find(item=>item.id===input.dataset.cutSegment);
   if(!s?.cut_ready){input.checked=false;return}
   if(input.checked)cutSelection.set(s.id,s.version);
   else cutSelection.delete(s.id);
   refreshCutBar(project);
  };
 });
}
function refreshCutBar(p){
 const bar=view.querySelector('.segment-cut-bar');
 if(!bar)return;
 const html=cutBarContent(p);
 if(bar.dataset.html===html)return;
 bar.innerHTML=html;bar.dataset.html=html;
 const clear=bar.querySelector('[data-clear-cut]'),last=bar.querySelector('[data-last-cut]');
 if(clear)clear.onclick=()=>{
  cutSelection.clear();
  view.querySelectorAll('[data-cut-segment]').forEach(input=>input.checked=false);
  refreshCutBar(project);
 };
 if(last)last.onclick=()=>playSegmentCut(project.segment_cut);
 bar.querySelector('[data-make-cut]').onclick=()=>makeSegmentCut(project);
}
function playSegmentCut(cut){
 if(!cut?.url?.startsWith('/api/projects/'+encodeURIComponent(project.id)+'/'))return toast('剪片地址无效，请刷新项目');
 pauseOtherMedia();
 showModal(`<div class="panel-title"><h2>最近一次剪片</h2>
  <button type="button" class="square" aria-label="关闭" data-cancel>${icon('close')}</button></div>
  <p>第 ${e(cut.segments.join('、'))} 段 · ${e(cutSeconds(cut.duration))} 秒 · 仅供试看，未替换整片预览</p>
  <video class="quick-preview" controls playsinline src="${e(cut.url)}"></video>
  <div class="modal-actions"><button class="button secondary" data-dismiss type="button">关闭</button>
   <a class="button" href="${e(cut.url)}" download="${e(cut.filename)}">${icon('download',15)} 下载剪片</a></div>`);
 const player=modalBody.querySelector('video');
 modal.addEventListener('close',()=>player?.pause(),{once:true});
}
function makeSegmentCut(p){
 const selected=selectedForCut(p),epoch=navigationEpoch;
 if(!selected.length||!segmentTools(p,selected[0]))return;
 const ids=selected.map(s=>s.id);
 showModal(`<h2>剪成一个视频</h2>
  <p>按片序合成第 ${e(selected.map(s=>s.position).join('、'))} 段，共 ${ids.length} 段。</p>
  <p class="muted">只在本地剪辑已有视频。不会生成素材、改变暂停状态或替换整片预览。</p>
  <div class="modal-actions"><button type="button" class="button secondary" data-cancel>取消</button>
   <button type="button" class="button" data-submit>开始剪片</button></div>`,async()=>{
  if(epoch!==navigationEpoch||project?.id!==p.id)return;
  const button=modalBody.querySelector('[data-submit]');
  button.textContent='本地剪辑中…';
  let cut;
  try{cut=await api(`/api/projects/${encodeURIComponent(p.id)}/segment-cut`,{segment_ids:ids,version:p.version})}
  finally{button.textContent='开始剪片'}
  if(epoch!==navigationEpoch||project?.id!==p.id)return;
  project.segment_cut=cut;
  refreshCutBar(project);
  if(!modal.open||modalBody.querySelector('[data-submit]')!==button)return;
  playSegmentCut(cut);return false;
 });
}
async function toggleSegment(id){
 const p=project,epoch=navigationEpoch,s=p.segments.find(item=>item.id===id);
 if(!segmentTools(p,s)||busy)return;
 const resume=!!s.paused,action=resume?'resume':'pause';
 async function save(){
  if(epoch!==navigationEpoch||project?.id!==p.id||busy)return;
  busy=true;
  const switches=view.querySelectorAll('[data-toggle-segment]');
  switches.forEach(b=>b.disabled=true);
  try{
   const url='/api/projects/'+encodeURIComponent(p.id);
   await api(url+'/segment-control',{action,segment_id:id,version:p.version});
   const snapshot=await api(url).catch(()=>{throw Error('段落状态已保存，页面更新失败，请刷新查看')});
   if(epoch!==navigationEpoch||project?.id!==p.id)return;
   appliedRefreshSequence=++refreshSequence;
   project=snapshot;
   if(segment){
    const root=view.querySelector('.sd-page');
    openSegment(segment.id,root?.dataset.selected,root?.dataset.tab);
   }else{
    // Keep the same row under the pointer when the first pause adds the scope summary.
    const control=()=>Array.from(view.querySelectorAll('[data-toggle-segment]')).find(b=>b.dataset.toggleSegment===id);
    const top=control()?.getBoundingClientRect().top;
    renderProject();
    const updated=control();
    if(updated&&top!=null){
     updated.focus({preventScroll:true});
     globalThis.scrollBy?.(0,updated.getBoundingClientRect().top-top);
    }
   }
   const wait=rollbackWait(snapshot);
   const pending=p.jobs.some(j=>j.segment_id===id&&['video','video_retake'].includes(j.kind)&&
    ['submitting','submitted','running','unknown'].includes(j.state));
   toast(`第 ${s.position} 段`+(resume?'已恢复'+(wait?'，还需'+wait:''):'已暂停'+(pending?'，已提交的视频可能继续生成并计费':'')));
  }finally{busy=false;switches.forEach(b=>b.disabled=false)}
 }
 if(resume&&!p.paused&&p.automation_enabled!==false){
  const plan=segmentDurationPlan(p,s);
  showModal(`<h2>继续第 ${e(s.position)} 段</h2>
   <p>${e(s.title)}${plan?' · '+e(planTiming(plan)):''}</p>
   <p class="issue">自动制作已开启，恢复后可能提交首拍并计费。保留已有素材，不自动重拍。</p>
   <div class="modal-actions"><button class="button secondary" type="button" data-cancel>取消</button>
    <button class="button" type="button" data-submit>继续本段</button></div>`,save);
 }else try{await save()}catch(err){toast(err.message)}
}
function segmentCard(p,s,compact=false,counts=segmentCounts(p,s)){
 const {shots,frames,videos,jobs}=counts;
 const plan=segmentDurationPlan(p,s),target=shots.length||plan?.count||0;
 const timing=plan?planTiming(plan):p.duration_mode==='dynamic'?'待规划原片时长':p.api_seconds?'原片计划 '+shots.length+' 条':shots.length+' 个镜头';
 const chapter=compact&&hasChapters(p)&&s.chapter?'第 '+s.chapter+' 章':'';
 const old=kind=>shots.filter(x=>p.assets.some(a=>a.shot_id===x.id&&a.kind===kind&&['needs_review','historical'].includes(a.state))).length;
 const historic=!p.legacy&&p.engine_dir==='.'?` · 待核对旧首帧 ${old('image')} · 旧视频 ${old('video')}`:'';
 const missing=missingAssetStatus(p,s),work=segmentWork(p,s),earlier=oldVersionWork(p,s);
 const status=segmentStatus(p,s,jobs),number=e(String(s.position).padStart(2,'0'));
 const repair=segmentRepair(s);
 const warn=[missing,earlier,timelinePending(p,s)?'等待同步引擎分镜':'',!repair&&s.issue].filter(Boolean);
 const affected=shots.filter(x=>shotReview(p,x)?.tone==='bad').map(detailShotName);
 const warningTitle=warn[0]&&(/[a-f0-9]{20}|[\n{]/i.test(warn[0])||warn[0].length>86)
  ?(!repair&&s.status==='blocked'?'本段受阻，查看原因':affected.length?'本版剪辑中 '+affected.join('、')+' 未通过审查':'查看本段制作问题'):warn[0];
 const control=rollbackControl(p,s);
 return `<article class="segment"${s.paused?' data-paused="true"':''} draggable="${compact&&!!control}" data-id="${e(s.id)}">
  <button type="button" class="segment-open" data-open-segment="${e(s.id)}">
   <span class="segment-index">${number}</span>
   <span class="segment-name"><b>${e(s.title||'第 '+number+' 段')}</b>
    <small>${chapter?e(chapter)+' · ':''}${e(segmentTime(p,s))} · ${e(timing)}</small></span>
   <span class="segment-state ${repair?'work':s.status==='blocked'?'bad':''}" title="${e(status)}">${e(!compact&&s.status==='待检查'&&status==='待检查'?s.stage+'待检查':status)}</span>${icon('chevron-right',18)}
  </button>
  ${compact?'':segmentSteps(s)}
  ${work?`<p class="work">${e(work)}</p>`:''}
  ${repair&&s.issue?`<details class="history-group"><summary>上次未通过原因</summary><p>${e(s.issue)}</p></details>`:''}
  ${warn.length?`<details class="segment-warnings"><summary>${icon('alert',16)} <span>${e(compact?'查看问题':warningTitle)}</span> ${icon('chevron-down',14)}</summary>${warn.map(w=>`<p>${e(w)}</p>`).join('')}</details>`:''}
  ${compact?'':shotGallery(p,s,shots)}
  <div class="segment-foot">
   <span>${icon('image',15)} ${p.legacy?'历史首帧':'首帧'} ${e(frames)}/${e(target)}</span>
   <span>${icon('video',16)} ${p.legacy?'历史视频':'视频'} ${e(videos)}/${e(target)}</span>
   ${segmentControls(p,s)}
   ${control}
   <details><summary>制作明细 ${icon('chevron-down',13)}</summary>
    ${s.cut_ready===false&&s.cut_reason?`<p>剪片 · ${e(s.cut_reason)}</p>`:''}
    ${plan&&!shots.length?'<p>本段已规划时长，尚未登记原片分镜。</p>':`<p>${e(status)} · 已登记首帧候选 ${currentFrameCandidateCount(p,s)}/${shots.length} · ${s.media?.registered_images!=null?`已登记镜头图 ${e(s.media.registered_images)}/${shots.length} · `:''}已绑定首帧 ${e(frames)}/${shots.length}${s.media?.reviewed_images!=null?` · 已审首帧 ${e(s.media.reviewed_images)}/${shots.length} · ${e(s.media.generation_check)}`:''} · ${p.legacy?'历史视频':'视频'} ${e(videos)}/${shots.length}${historic}</p>`}
   </details>
  </div>
 </article>`;
}

function chapterLabel(s){
 return s.chapter?'第 '+s.chapter+' 章'+(s.chapter_title?' · '+s.chapter_title:''):'待归章';
}
function hasChapters(p){
 return p.chapters?.length>1||p.segments.some(s=>s.chapter>1);
}
function chapterGroup(p,segments){
 let shots=0,frames=0,videos=0,editing=0,blocked=0,pending=0;
 const active=new Set(),repairs=new Set();
 const cards=segments.map(s=>{
  const counts=segmentCounts(p,s),{jobs}=counts;
  shots+=counts.shots.length||segmentDurationPlan(p,s)?.count||0;frames+=counts.frames;videos+=counts.videos;
  if(['剪辑','完成'].includes(s.stage))editing++;
  const reviews=counts.shots.filter(x=>shotReview(p,x)).map(x=>shotSummary(p,x).tone);
  const repair=segmentRepair(s);
  if(repair)repairs.add(repair);
  if((!repair&&s.status==='blocked')||s.media?.missing||reviews.includes('bad')||jobs.some(j=>j.state==='failed'))blocked++;
  else if(s.status==='待检查'||(!repair&&s.issue)||s.storyboard_review_stale||s.frame_readiness_issue||s.media?.unknown||
    reviews.includes('warn')||jobs.some(j=>j.state==='unknown')||oldVersionWork(p,s))pending++;
  for(const j of jobs){
   if(['submitting','submitted','running'].includes(j.state))
    active.add(({director:'分镜',art:'美术',review:'审查',video:'视频',video_retake:'视频重做'})[j.kind]||s.stage);
  }
  return segmentCard(p,s,false,counts);
 }).join('');
 const next=segments.find(s=>!s.paused&&!['剪辑','完成'].includes(s.stage));
 const paused=segments.filter(s=>s.paused).length;
 const status=[
  paused?badge(paused+' 段暂停','warn'):'',
  blocked?badge(blocked+' 段异常','bad'):'',
  pending?badge(pending+' 段待核','warn'):'',
  ...[...repairs].map(label=>badge(label,label.startsWith('等待')?'warn':'active')),
  active.size?badge([...active].join('、')+'进行中','active'):''
 ].join('')||(next?badge(next.stage+'阶段'):badge(segments.every(s=>s.stage==='完成')?'段落已完成':'已进入剪辑','good'));
 const first=segments[0],planned=plannedShots(p);
 const timing=planned?`<span>本章预剪 ${cutSeconds(segments.at(-1).end-first.start)} 秒</span>`:'';
 return `<details class="chapter-group" data-chapter="${e(first.chapter||1)}">
  <summary>
   <span class="chapter-title">${e(chapterLabel(first))}</span>${icon('chevron-down',17)}
   <span class="chapter-progress">${timing}${shots?`<span>首帧 ${frames}/${shots}</span><span>视频 ${videos}/${shots}</span>`:planned?'<span>待登记原片计划</span>':'<span>尚无分镜</span>'}<span>进入剪辑 ${editing}/${segments.length} 段</span></span>
   <span class="chapter-status">${status}</span>
  </summary>${cards}
 </details>`;
}
function segmentBoardHTML(p){
 const board=segmentMode==='board',reason=rollbackReason(p);
 // Group in timeline order. Positions and the preview belong to the entire project.
 const groups=[];
 for(const s of p.segments){
  if(!groups.length||groups.at(-1)[0].chapter!==s.chapter)groups.push([]);
  groups.at(-1).push(s);
 }
 // When a revised excerpt is pending, keep it in place without guessing its chapter.
 const multi=hasChapters(p)&&groups.every((group,i)=>group[0].chapter&&
  (!i||groups[i-1][0].chapter<group[0].chapter));
 const chapterCount=p.chapters?.length||(multi?groups.length:0);
 const options=group=>group.map(s=>`<option value="${e(s.id)}">${e(String(s.position).padStart(2,'0'))} · ${e(segmentTime(p,s))} · ${e(s.stage)}${segmentRepair(s)?' · '+e(segmentRepair(s)):s.status==='blocked'?'受阻':''}${s.paused?' · 已暂停':''} · ${e(s.title)}</option>`).join('');
 const jump=!multi&&p.segments.length<3?'':`<label class="segment-jump">定位段落 ${icon('chevron-down',14)}
  <select aria-label="定位段落"><option disabled selected value="">选择段落</option>${multi?groups.map(group=>`<optgroup label="${e(chapterLabel(group[0]))}">${options(group)}</optgroup>`).join(''):options(p.segments)}</select></label>`;
 const head=`<div class="segments-title"><h2>段落进度 <span class="count">${p.segments.length}</span></h2>
  ${jump}${switchButtons('mode',[['list','list','段落列表'],['board','board','阶段看板']],segmentMode)}</div>`;
 if(!p.segments.length){
  if(chapterCount>1)return head+`<p class="segment-hint">共 ${chapterCount} 章，按全剧段落顺序统一剪辑。</p>`+
   p.chapters.map(c=>`<div class="chapter-group"><div class="chapter-pending"><b>${e(chapterLabel(c))}</b><span>${p.api_seconds?'待分镜估时':'待拆段'}</span></div></div>`).join('');
  if(p.api_seconds)return head+`<div class="empty">${icon('layers',36)}<b>${p.script_id?'等待导演分镜':'等待剧本定稿'}</b><p>按对白、动作和剪点排好分镜后，这里会显示故事段和预剪时间。</p></div>`;
  return head+`<div class="empty">${icon('layers',36)}<b>${p.script_id?'等待拆分段落':'还没有段落'}</b><p>Codex 拆分段落和镜头后，这里会显示每段的制作进度。</p></div>`;
 }
 const cut=cutBar(p);
 const old=p.api_seconds&&!plannedShots(p)&&!p.shots.length?'旧版分段尚未绑定镜头，片长待分镜确认。':'';
 const hint=old+(chapterCount>1?`共 ${chapterCount} 章，按全剧段落顺序统一剪辑。`:'')+(reason||(board?'拖动段落到较早的阶段即可回退。后续阶段由系统推进。':''));
 const content=board?`<div class="board">${stages.map(stage=>{
  const matches=p.segments.filter(s=>s.stage===stage);
  return `<div class="column" data-stage="${stage}">
   <div class="column-head">${stage}<span class="count">${matches.length}</span></div>
   ${matches.map(s=>segmentCard(p,s,true)).join('')}
  </div>`;
 }).join('')}</div>`:multi?groups.map(group=>chapterGroup(p,group)).join(''):p.segments.map(s=>segmentCard(p,s)).join('');
 return segmentScopeHTML(p)+durationPlanHTML(p)+head+cut+(hint?`<p class="segment-hint">${e(hint)}</p>`:'')+content;
}

function locateSegment(id){
 const target=Array.from(view.querySelectorAll('.segment-open')).find(el=>el.dataset.openSegment===id);
 if(!target)return;
 const chapter=target.closest('.chapter-group');
 if(chapter)chapter.open=true;
 target.focus({preventScroll:true});
 target.scrollIntoView({block:'start',inline:'center'});
}
function wireSegmentCards(p){
 wireSegmentControls(view);
 refreshCutBar(p);
 for(const selector of ['.segment-jump select','.parallel-jump select']){
  const jump=view.querySelector(selector);
  if(jump)jump.onchange=()=>{locateSegment(jump.value);jump.selectedIndex=0};
 }
 document.querySelectorAll('[data-play-clip]').forEach(b=>b.onclick=()=>shotClip(p,b.dataset.playClip));
 document.querySelectorAll('button[data-mode]').forEach(button=>button.onclick=()=>{
  if(segmentMode===button.dataset.mode)return;
  segmentMode=button.dataset.mode;remember('segments',segmentMode);renderProject();
  view.querySelector('button[data-mode="'+segmentMode+'"]')?.focus({preventScroll:true});
 });
 document.querySelectorAll('[data-open-shot]').forEach(button=>button.onclick=()=>openSegment(button.dataset.segment,button.dataset.openShot));
 document.querySelectorAll('[data-open-segment]').forEach(button=>button.onclick=()=>openSegment(button.dataset.openSegment));
 document.querySelectorAll('[data-open-plan]').forEach(button=>button.onclick=()=>openSegment(button.dataset.openPlan,null,'plan'));
 document.querySelectorAll('[data-rollback]').forEach(select=>select.onchange=chooseRollback);
 const columns=document.querySelectorAll('.column[data-stage]');
 let dragged=null;
 function endDrag(){
  dragged=null;busy=false;
  columns.forEach(column=>column.classList.remove('dragover','available'));
 }
 columns.forEach(column=>{
  column.querySelectorAll('.segment[draggable="true"]').forEach(card=>{
   card.ondragstart=ev=>{
    dragged=p.segments.find(s=>s.id===card.dataset.id);
    if(!dragged||rollbackReason(p)){ev.preventDefault();return}
    busy=true;ev.dataTransfer.setData('text/plain',dragged.id);ev.dataTransfer.effectAllowed='move';
    columns.forEach(c=>c.classList.toggle('available',stages.indexOf(c.dataset.stage)<stages.indexOf(dragged.stage)));
   };
   card.ondragend=endDrag;
  });
  column.ondragover=ev=>{
   if(!dragged||!column.classList.contains('available'))return;
   ev.preventDefault();column.classList.add('dragover');
  };
  column.ondragleave=ev=>{if(!column.contains(ev.relatedTarget))column.classList.remove('dragover')};
  column.ondrop=ev=>{
   ev.preventDefault();
   const id=dragged?.id;endDrag();
   if(id&&stages.indexOf(column.dataset.stage)<stages.indexOf(p.segments.find(s=>s.id===id)?.stage))rollback(id,column.dataset.stage);
  };
 });
}
function rollback(id,target,savedNote='',inFlight=false){
 const p=project,epoch=navigationEpoch,s=p.segments.find(x=>x.id===id);
 if(!s)return;
 const reason=rollbackReason(p);
 if(reason){toast(reason);return}
 if(!stages.includes(target)||stages.indexOf(target)>=stages.indexOf(s.stage)){toast('只能回退到之前的阶段');return}
 const active=inFlight||p.jobs.some(j=>j.segment_id===id&&['video','video_retake'].includes(j.kind)&&['submitting','submitted','running','unknown'].includes(j.state));
 const wait=rollbackWait(p,s);
 showModal(`<h2>回退到${e(target)}</h2>
  <p>第 ${e(s.position)} 段 · ${e(s.title)} · 当前阶段为${e(s.stage)}。</p>
  <p>保留已有素材并重新审查，取消本段尚未提交的视频任务。付费重拍仍需另行确认。</p>
  ${wait?`<p class="muted">回退后需${wait}，才能自动推进。</p>`:''}
  ${active?'<p class="issue" role="alert">视频已提交、正在提交或状态不明，无法保证撤回，可能继续生成并产生费用。确认后才回退。</p>':''}
  <label for="note">修改意见（选填）</label>
  <textarea id="note" placeholder="留空时，Codex 将自行检查并修复">${e(savedNote)}</textarea>
  <div class="modal-actions">
  <button class="button secondary" type="button" data-cancel>取消</button>
  <button class="button" type="button" data-submit>${active?'确认回退':'回退到'+e(target)}</button></div>`,async()=>{
  if(epoch!==navigationEpoch)return;
  const input=document.querySelector('#note'),note=input.value;
  try{
   await api(`/api/projects/${p.id}/segments/${id}/rollback`,{stage:target,version:s.version,note,confirm:active});
  }catch(err){
   // A video may have started since the dialog opened. Keep the displayed
   // segment version and note, and require a new, explicit confirmation.
   if(!active&&err.status===409&&err.message.includes('视频正在生成')&&
      epoch===navigationEpoch&&modal.open&&document.querySelector('#note')===input){
    modal.close();rollback(id,target,note,true);return false;
   }
   throw err;
  }
  if(epoch!==navigationEpoch||!modal.open||document.querySelector('#note')!==input)return;
  const detail=segment?.id===id&&document.querySelector('.sd-page');
  if(detail)await openProject(p.id,projectTab,id,detail.dataset.selected,detail.dataset.tab);
  else await openProject(p.id,'overview');
  if(project?.id===p.id&&!segment&&projectTab==='overview')locateSegment(id);
  if(project?.id===p.id)toast(`第 ${s.position} 段已回退到${target}${wait?'，请'+wait:''}`);
 });
}
