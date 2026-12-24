// Whole-film preview, cut navigation and playback of review evidence.

function historicalPreview(asset,project){return ['historical','历史预览','needs_review'].includes(asset.state)||asset.script_id!==project.script_id}
function previewNotificationStatus(p,preview){
 if(!preview||historicalPreview(preview,p))return '';
 const pending=(p.events||[]).some(event=>{if(event.kind!=='preview_ready'||event.state!=='pending')return false;try{return JSON.parse(event.payload||'{}').asset_id===preview.id}catch{return false}});
 if(!pending)return '';
 if(!assetAvailable(preview))return '预览文件不可用，通知等待核对。';
 if(p.paused)return '预览已可查看；项目暂停，通知等待恢复。';
 if(p.automation_enabled===false)return '预览已可查看；自动制作关闭，通知尚未发送。';
 const oldVideoCheck=(p.events||[]).some(event=>{
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))return false;
  try{const x=JSON.parse(event.payload||'{}');if(x.reason!=='旧视频可替换预览占位'||x.preview_asset_id!==preview.id)return false;
   return event.state==='pending'||(p.jobs||[]).some(j=>j.kind==='codex'&&['queued','running'].includes(j.state)&&
    (j.request_key==='local:'+event.id||j.request_key?.startsWith('local:'+event.id+':retry:')))}catch{return false}
 });
 if(oldVideoCheck)return '预览已可查看；旧视频是否替换占位正在核对，通知暂缓。';
 const inFlight=(p.jobs||[]).some(j=>['video','video_retake'].includes(j.kind)&&['queued','submitting','submitted','running'].includes(j.state)&&
  (p.segments||[]).some(s=>s.id===j.segment_id&&s.version===j.segment_version&&s.script_id===j.script_id));
 return inFlight?'预览已可查看；当前视频仍在处理，完成后再通知。':'预览通知等待发送或完成本地核对。';
}
function cutSegment(p,shotId,previewId){
 const preview=(p.assets||[]).find(a=>a.id===previewId&&a.kind==='preview');
 if(!preview||historicalPreview(preview,p))return null;
 const matches=(p.shots||[]).filter(s=>s.engine_id===shotId);
 if(matches.length!==1)return null;
 return (p.segments||[]).find(s=>s.id===matches[0].segment_id)||null;
}
function avTime(value){
 return Number.isFinite(value)&&value>=0?Number(value.toFixed(3))+' 秒':'时间待核实';
}
function avRangeButton(start,end,label){
 if(!Number.isFinite(start)||!Number.isFinite(end)||start<0||end<=start)return '<span class="av-missing">回看范围待核实</span>';
 const range=Number(start.toFixed(3))+'–'+avTime(end);
 return `<button class="button secondary av-play" type="button" data-av-start="${start}" data-av-end="${end}" aria-pressed="false">▶ ${e(label)} <span>${range}</span></button>`;
}
function avFindings(item){
 const status=({uninspected:'待核实',partial:'仅部分核实',failed:'发现问题',inspected:'有审查记录'})[item.status]||'待核实';
 const flags=(item.placeholder?' · 含占位':'')+(item.source?' · '+e(item.source):'');
 const rows=(item.issues||[]).map(i=>{
  const level=['blocker','warning','info'].includes(i.level)?i.level:'info';
  const when=Number.isFinite(i.time)?' · '+avTime(i.time):'';
  return `<li class="av-${level}"><strong>${({blocker:'阻断',warning:'注意',info:'提示'})[level]}${when}</strong> ${e(i.message||i.code||'内容待核实')}${i.source?` <small>来源 · ${e(i.source)}</small>`:''}</li>`;
 }).join('');
 return `<div class="av-status">${status}${flags}</div>${rows?`<ul class="av-issues">${rows}</ul>`:''}`;
}
function avHandoff(data){
 const fields={type:'切换方式',orientation_cue:'方位线索',match:'接切要对上的画面',action_props:'动作与道具',character_eyeline:'人物与视线',time_space:'时空衔接',visual_bridge:'画面衔接',sound_bridge:'声音衔接'};
 if(!data||!Object.keys(fields).some(k=>data[k]))return '<p class="av-missing">切镜衔接依据待核实</p>';
 const rows=Object.entries(fields).map(([key,label])=>{
  const value=data[key];
  return `<dt>${label}</dt><dd>${e(typeof value==='string'?value||'待核实':value?JSON.stringify(value):'待核实')}</dd>`;
 }).join('');
 return `<details class="av-handoff"><summary>查看衔接设计</summary><dl>${rows}</dl></details>`;
}
function avClues(clip){
 const rows=[['自动识别文字',clip.transcript],['口部运动候选',clip.mouth_note]]
  .filter(([,text])=>typeof text==='string'&&text.trim())
  .map(([label,text])=>`<div><b>${label}</b> ${e(text)}</div>`).join('');
 return rows?`<div class="av-clues">${rows}<small>仅供定位。实际说话人、对白和口型同步仍需核实。</small></div>`:'';
}
function avReviewHTML(data){
 if(!data?.summary||!Array.isArray(data.clips)||!Array.isArray(data.cuts))throw Error('审片报告格式异常');
 const stats=Object.entries({shots:'镜头',cuts:'切点',issues:'问题',unverified:'待核实'}).map(([key,label])=>
  `<span>${label} <b>${e(data.summary[key]??'—')}</b></span>`).join('');
 const cuts=data.cuts.map(c=>{
  const sides=!c.placeholder&&[c.seek,c.time,c.end].every(Number.isFinite)&&c.seek>=0&&c.seek<c.time&&c.time<c.end
   ?avRangeButton(c.seek,c.time,'切前')+avRangeButton(c.time,c.end,'切后'):'';
  return `<article class="av-entry"><div class="av-row"><strong>${e(c.from_shot)} → ${e(c.to_shot)} · ${avTime(c.time)}</strong>${avRangeButton(c.seek,c.end,'回看切点')}</div>${sides}${avFindings(c)}${avHandoff(c.handoff)}</article>`;
 }).join('');
 const clips=data.clips.map(c=>{
  const lines=(c.dialogue||[]).map(d=>{
   const inClip=['planned','marked'].includes(d.timing_source)&&[c.start,c.end,d.start,d.end].every(Number.isFinite)&&c.start<=d.start&&d.start<d.end&&d.end<=c.end;
   const timing=d.timing_source==='marked'?'剪辑标注，需回听核实':'计划时段，实际发声待核实';
   const delivery=({on_screen:'画内对白',offscreen_in_scene:'同场画外对白'})[d.delivery]||d.delivery;
   const cue=d.delivery==='on_screen'&&d.mouth_cue;
   const replay=cue&&cue.replay_start>=c.start&&cue.replay_end<=c.end?avRangeButton(cue.replay_start,cue.replay_end,'回看口型'):'';
   const text=[d.speaker||'说话人待核实',delivery].filter(Boolean).map(e).join(' · ');
   return `<div class="av-row av-dialogue"><div><small>${text||'说话人待核实'} · ${inClip?timing:'发声时段待核实'}</small><div>${e(d.text||'台词待核实')}</div></div>${avRangeButton(inClip?d.start:null,d.end,'回听该句')}${replay}</div>`;
  }).join('');
  const replays=(c.replays||[]).map(r=>avRangeButton(r.start,r.end,r.label)).join('');
  const src=c.placeholder?'占位画面':c.take!=null?'素材 '+e(c.take):'素材来源待核实';
  const sourceRange=Number.isFinite(c.source_in)&&Number.isFinite(c.source_out)?' · 原素材 '+avTime(c.source_in)+' 至 '+avTime(c.source_out):'';
  return `<article class="av-entry"><div class="av-row"><strong>${e(c.shot)}</strong>${avRangeButton(c.start,c.end,'回看镜头')}</div><div class="av-source">${src}${sourceRange}</div>${avFindings(c)}${avClues(c)}${replays}${lines||'<p class="av-missing">未记录对白</p>'}</article>`;
 }).join('');
 return `<div class="av-stats">${stats}</div><p class="av-note">${e(data.note||'按预览剪辑清单定位，实际动作、口型和声音仍需播放核实。')}</p>
  <div class="av-tabs" role="group" aria-label="审片内容"><button type="button" data-av-tab="cuts" aria-pressed="${!!cuts}">切点与衔接</button><button type="button" data-av-tab="clips" aria-pressed="${!cuts}">镜头与对白</button></div>
  <div class="av-list" data-av-list="cuts" ${cuts?'':'hidden'}>${cuts||'<p>单镜头预览没有切点。</p>'}</div>
  <div class="av-list" data-av-list="clips" ${cuts?'hidden':''}>${clips||'<p>暂无镜头记录。</p>'}</div>`;
}
function previewIssues(p,preview){
 const old=historicalPreview(preview,p);
 const summary=!old&&p.av_review?.asset_id===preview.id?p.av_review:null;
 const findings=Array.isArray(summary?.findings)?summary.findings:[];
 if(!preview.issues&&!findings.length&&!summary?.unverified)return '';
 const rows=findings.map(row=>{
  const level=['blocker','warning','info'].includes(row.level)?row.level:'info';
  const where=row.shot||[row.from_shot,row.to_shot].filter(Boolean).join(' → ');
  const label=({blocker:'阻断',warning:'注意',info:'提示'})[level];
  return `<li class="av-${level}"><strong>${e(where)} · ${avTime(row.time)} · ${label}</strong> ${e(row.message||row.code||'待核实')}</li>`;
 }).join('');
 const heading=summary?`本版审片 · ${e(summary.issues??findings.length)} 个问题 · ${e(summary.unverified??0)} 项待核实`:'查看预览中的待处理问题';
 return `<details class="preview-issues"><summary>${heading}</summary>
  ${rows?'<ul class="av-issues">'+rows+'</ul>':''}
  ${old?'<p class="muted">以下为生成时记录，请以当前镜头和任务状态为准。</p>':''}
  ${preview.issues?'<p>生成时记录 · '+e(preview.issues)+'</p>':''}</details>`;
}
function avPanel(p,preview){
 const binding=JSON.stringify([p.id,p.script_id,p.storyboard_content_signature,preview.id,preview.script_id,preview.state,preview.review,preview.file_present,preview.file_revision,p.progress?.av_review?.revision]);
 return `<details id="av-review" data-asset="${e(preview.id)}" data-binding="${e(binding)}"><summary>审片报告 · 切点与对白回看</summary>
 <div class="av-tools"><span role="status" class="av-feedback">展开后读取本版预览记录</span><button type="button" class="button secondary" data-av-refresh>重新读取</button></div>
 <div class="av-body"></div></details>`;
}

let avPlayback=null;
function stopAvPlayback(pause=true){
 const old=avPlayback;if(!old)return;
 avPlayback=null;
 old.cleanup();
 if(pause)old.video.pause();
}
function pauseOtherMedia(keep){
 if(avPlayback&&avPlayback.video!==keep)stopAvPlayback();
 for(const item of view.querySelectorAll?.('video,audio')||[])if(item!==keep&&!item.paused)item.pause();
}
document.addEventListener?.('play',event=>{
 if(event.target?.matches?.('video,audio'))pauseOtherMedia(event.target);
},true);

function showPlayback(video){
 const bounds=video.getBoundingClientRect?.();
 if(bounds&&(bounds.top<50||bounds.bottom>globalThis.innerHeight)){
  video.scrollIntoView({block:'nearest',inline:'nearest'});
 }
}
function replayRange(video,start,end,button,feedback,current){
 if(!video||!current()||!Number.isFinite(start)||!Number.isFinite(end)||start<0||end<=start)return;
 stopAvPlayback();pauseOtherMedia(video);showPlayback(video);
 const run={video};avPlayback=run;
 let frame=null;
 const valid=()=>avPlayback===run&&current()&&video.isConnected;
 const finish=(message,atEnd=false)=>{
  if(avPlayback!==run)return;
  stopAvPlayback();
  if(atEnd)video.currentTime=end;
  if(current())feedback.textContent=message;
 };
 const check=()=>{
  if(!valid()){finish('');return}
  if(!video.seeking&&video.currentTime>=end)finish('回看结束，可再次点击播放。',true);
 };
 const tick=()=>{check();if(avPlayback===run)frame=requestAnimationFrame(tick)};
 const manualPause=()=>{if(video.paused&&avPlayback===run){stopAvPlayback(false);if(current())feedback.textContent='回看已暂停。'}};
 const fail=()=>finish('无法播放该范围，请检查预览文件。');
 const metadata=()=>{
  if(!valid()){finish('');return}
  if(Number.isFinite(video.duration))end=Math.min(end,video.duration);
  if(start>=end){fail();return}
  try{video.currentTime=start}catch{fail();return}
  feedback.textContent='正在回看 '+avTime(start)+' 至 '+avTime(end);
  button.setAttribute('aria-pressed','true');
  video.addEventListener('timeupdate',check);
  video.addEventListener('pause',manualPause);
  video.addEventListener('ended',check);
  frame=requestAnimationFrame(tick);
  try{video.play().catch(fail)}catch{fail()}
 };
 run.cleanup=()=>{
  if(frame!==null)cancelAnimationFrame(frame);
  video.removeEventListener('loadedmetadata',metadata);
  video.removeEventListener('error',fail);
  video.removeEventListener('timeupdate',check);
  video.removeEventListener('pause',manualPause);
  video.removeEventListener('ended',check);
  button.setAttribute('aria-pressed','false');
  if(current())feedback.textContent='本次回看已停止。';
 };
 video.addEventListener('error',fail);
 if(video.readyState>=1)metadata();
 else{
  feedback.textContent='正在读取预览时长…';
  video.addEventListener('loadedmetadata',metadata,{once:true});
  try{video.load()}catch{fail()}
 }
}

function installFirstLook(p){
 const box=view.querySelector('.first-look');
 if(!box||box.dataset.bound)return;
 const video=view.querySelector('#project-preview video'),hint=box.querySelector('.av-feedback');
 const epoch=navigationEpoch, details=box.querySelector('details');
 const current=()=>box.isConnected&&details.open&&navigationEpoch===epoch&&project?.id===p.id&&!segment&&
  !previewDeferred&&view.querySelector('#project-preview video')===video;
 box.dataset.bound='1';box.dataset.epoch=String(epoch);
 details.ontoggle=()=>{if(!details.open&&avPlayback?.video===video)stopAvPlayback()};
 box.onclick=event=>{
  const button=event.target.closest('[data-av-start]');
  if(!button||!current())return;
  replayRange(video,Number(button.dataset.avStart),Number(button.dataset.avEnd),button,hint,current);
 };
}
function installAvReview(p){
 const check=view.querySelector('[data-cut-check]');
 if(check)check.onclick=()=>openCutCheck(p,check.dataset.cutCheck);
 installFirstLook(p);
 const panel=view.querySelector('#av-review');
 if(!panel||panel.dataset.bound)return;
 panel.dataset.bound='1';panel.dataset.epoch=String(navigationEpoch);
 const epoch=navigationEpoch,asset=panel.dataset.asset;
 const video=view.querySelector('#project-preview video'),body=panel.querySelector('.av-body');
 const feedback=panel.querySelector('.av-feedback'),reload=panel.querySelector('[data-av-refresh]');
 const source=assetURL({id:asset},p.id);
 const videoSource=assetURL(p.assets?.find(a=>a.id===asset)||{id:asset},p.id);
 const current=()=>navigationEpoch===epoch&&project?.id===p.id&&!segment&&panel.isConnected&&
  view.querySelector('#av-review')===panel&&video?.getAttribute('src')===videoSource&&view.querySelector('#project-preview video')===video;
 async function load(){
  if(!current()||panel.dataset.loading||previewDeferred)return;
  panel.dataset.loading='1';reload.disabled=true;feedback.textContent='正在读取审片报告…';
  try{
   const data=await api(source+'/av-review');
   if(!current()||previewDeferred)return;
   body.innerHTML=avReviewHTML(data);
   panel.dataset.loaded='1';
   feedback.textContent='本版预览 · '+new Date().toLocaleTimeString('zh-CN',{hour12:false})+' 读取';
  }catch(err){
   if(!current())return;
   feedback.textContent='报告读取失败，'+err.message+'。可以重新读取或直接播放原片。';
   body.innerHTML='';delete panel.dataset.loaded;
  }finally{delete panel.dataset.loading;reload.disabled=false}
 }
 panel.ontoggle=()=>{
  if(panel.open){if(!panel.dataset.loaded)load()}
  else if(avPlayback?.video===video)stopAvPlayback();
 };
 reload.onclick=()=>{if(!current()||previewDeferred)return;stopAvPlayback();load()};
 body.onclick=event=>{
  const button=event.target.closest('button');
  if(!button||!current()||panel.dataset.loading||!panel.open)return;
  if(previewDeferred){feedback.textContent='已有新版预览，请暂停后核对。';return}
  if(button.dataset.avTab){
   stopAvPlayback();
   body.querySelectorAll('[data-av-tab]').forEach(x=>x.setAttribute('aria-pressed',String(x===button)));
   body.querySelectorAll('[data-av-list]').forEach(x=>{x.hidden=x.dataset.avList!==button.dataset.avTab});
   feedback.textContent='点击时间范围可单次回看。';return;
  }
  if(button.dataset.avStart!==undefined){
   replayRange(video,Number(button.dataset.avStart),Number(button.dataset.avEnd),button,feedback,current);
  }
 };
}

function installCutNavigator(p){
 view.querySelectorAll('[data-review-section]').forEach(button=>button.onclick=()=>{
  const panel=view.querySelector(button.dataset.reviewSection==='av'?'#av-review':'.first-look details');
  if(!panel||previewDeferred||project?.id!==p.id||project.release_review?.asset_id!==button.dataset.preview)return toast('预览已变化，请重新核对');
  panel.open=true;
  panel.querySelector('summary').focus({preventScroll:true});
  panel.scrollIntoView({block:'center'});
 });
 view.querySelectorAll('[data-review-segment]').forEach(button=>button.onclick=()=>{
  const target=project?.segments.find(s=>s.id===button.dataset.reviewSegment);
  if(previewDeferred||!target||project.id!==p.id||project.release_review?.asset_id!==button.dataset.preview)return toast('预览已变化，请重新核对');
  openSegment(target.id,null,'reviews');
 });
 view.querySelectorAll('[data-review-shot]').forEach(button=>button.onclick=()=>{
  const name=button.dataset.reviewShot;
  const target=project&&cutSegment(project,name,button.dataset.preview);
  if(previewDeferred||!target||project?.id!==p.id)return toast('预览已变化，请重新核对');
  openSegment(target.id,project.shots.find(x=>x.engine_id===name)?.id,'reviews');
 });
 const panel=document.querySelector('#preview-cuts');if(!panel)return;
 panel.ontoggle=async()=>{
  if(!panel.open||panel.dataset.loaded||panel.dataset.loading)return;
  panel.dataset.loading='1';const target=panel.querySelector('.cut-items');
  try{
   const data=await api(`/api/projects/${encodeURIComponent(p.id)}/assets/${encodeURIComponent(panel.dataset.asset)}/cuts`);
   if(!panel.isConnected)return;
   target.innerHTML=data.cuts.length?'<p class="muted">播放按钮从切镜前约一秒开始；可进入相关段落修改，历史预览不关联当前段落。</p>'+data.cuts.map(c=>{
    const from=cutSegment(p,c.from_shot,panel.dataset.asset),to=cutSegment(p,c.to_shot,panel.dataset.asset);
    const links=[{segment:from,shot:c.from_shot},{segment:to,shot:c.to_shot}].filter((x,i,all)=>x.segment&&all.findIndex(y=>y.shot===x.shot)===i);
    return `<div class="shot"><span><button type="button" class="button secondary" data-cut-seek="${e(c.seek)}">播放 ${e(c.from_shot)} → ${e(c.to_shot)} · ${e(c.time)} 秒${c.placeholder?' · 含占位':''}</button></span><span>${links.map(x=>`<button type="button" class="button secondary" data-cut-shot="${e(x.shot)}" data-cut-segment="${e(x.segment.id)}">查看 ${e(x.shot)}</button>`).join(' ')}</span></div>`;
   }).join(''):'<p class="muted">该预览只有一个镜头，没有切镜。</p>';
   target.querySelectorAll('[data-cut-seek]').forEach(button=>button.onclick=()=>{const video=document.querySelector('#project-preview video');if(!video||!panel.isConnected||previewDeferred||project?.id!==p.id||segment)return;stopAvPlayback();pauseOtherMedia(video);showPlayback(video);video.currentTime=Number(button.dataset.cutSeek);video.play().catch(()=>toast('请点击播放器开始播放'));});
   target.querySelectorAll('[data-cut-segment]').forEach(button=>button.onclick=()=>{
    if(!project||cutSegment(project,button.dataset.cutShot,panel.dataset.asset)?.id!==button.dataset.cutSegment){toast('预览或段落已变化，请刷新后核对');return}
    openSegment(button.dataset.cutSegment,p.shots.find(x=>x.engine_id===button.dataset.cutShot)?.id);
   });
   panel.dataset.loaded='1';
  }catch(err){target.textContent='无法读取切镜清单：'+err.message+'；可直接播放预览。'}finally{delete panel.dataset.loading}
 };
}

function previewTimingStatus(p,preview){
 if(!preview)return '';
 for(const event of p.events){
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))continue;
  let info;try{info=JSON.parse(event.payload||'{}')}catch{continue}
  if(info.reason!=='预览时间轴需核对'||info.script_id!==p.script_id)continue;
  if(event.state==='pending'&&info.preview_asset_id===preview.id){
   if(p.paused)return '项目已暂停，预览时间轴复核等待继续';
   if(p.engine_hold)return '引擎停止标记生效，预览时间轴复核等待核对';
   return p.automation_enabled?'预览时间轴等待 Codex 复核，完成通知暂缓':'预览时间轴等待复核；自动制作未启用，完成通知暂缓';
  }
  if(event.state==='claimed'){
   const key='local:'+event.id;
   const job=p.jobs.find(j=>j.kind==='codex'&&['queued','running','unknown'].includes(j.state)&&(j.request_key===key||j.request_key?.startsWith(key+':retry:')));
   if(job)return job.state==='unknown'?'预览复核状态待核实，完成通知暂缓':job.state==='queued'?(p.paused?'项目已暂停，预览复核等待继续':p.engine_hold?'引擎停止标记生效，预览复核等待核对':p.automation_enabled?'预览复核等待 Codex 启动，完成通知暂缓':'自动制作未启用，预览复核等待启动'):'Codex 正在复核预览时间轴，完成通知暂缓';
  }
 }
 return '';
}
function previewVideoReviewStatus(p,preview){
 if(!preview)return '';
 for(const event of p.events){
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))continue;
  let info;try{info=JSON.parse(event.payload||'{}')}catch{continue}
  if(info.reason!=='视频审查需复核'||info.script_id!==p.script_id)continue;
  if(event.state==='pending'&&info.preview_asset_id===preview.id){
   if(p.paused)return '项目已暂停，视频审查复核等待继续';
   if(p.engine_hold)return '引擎停止标记生效，视频审查复核等待核对';
   return p.automation_enabled?'视频审查变化等待 Codex 复核':'视频审查变化等待复核；自动制作未启用';
  }
  if(event.state==='claimed'&&(info.preview_asset_id===preview.id||(preview.issues||'').includes('视频文件或候选在审查后变化'))){
   const key='local:'+event.id;
   const job=p.jobs.find(j=>j.kind==='codex'&&['queued','running','unknown'].includes(j.state)&&(j.request_key===key||j.request_key?.startsWith(key+':retry:')));
   if(job)return job.state==='unknown'?'视频审查复核状态待核实':job.state==='queued'?(p.paused?'项目已暂停，视频审查复核等待继续':p.engine_hold?'引擎停止标记生效，视频审查复核等待核对':p.automation_enabled?'视频审查复核等待 Codex 启动':'自动制作未启用，视频审查复核等待启动'):'Codex 正在复核视频审查变化';
  }
 }
 return '';
}
function previewAudioReviewStatus(p,preview){
 if(!preview)return '';
 for(const event of p.events){
  if(event.kind!=='local_continuation'||!['pending','claimed'].includes(event.state))continue;
  let info;try{info=JSON.parse(event.payload||'{}')}catch{continue}
  if(info.reason!=='预览对白需核对'||info.script_id!==p.script_id||info.preview_asset_id!==preview.id)continue;
  if(event.state==='pending'){
   if(p.paused)return '项目已暂停，对白问题等待核对';
   if(p.engine_hold)return '引擎停止标记生效，对白问题等待核对';
   return p.automation_enabled?'对白问题等待 Codex 核对':'对白问题等待核对；自动制作未启用';
  }
  const key='local:'+event.id;
  const job=p.jobs.find(j=>j.kind==='codex'&&['queued','running','unknown'].includes(j.state)&&(j.request_key===key||j.request_key?.startsWith(key+':retry:')));
  if(job)return job.state==='unknown'?'对白核对状态待核实':job.state==='queued'?(p.paused?'项目已暂停，对白核对等待继续':p.engine_hold?'引擎停止标记生效，对白核对等待核对':p.automation_enabled?'对白核对等待 Codex 启动':'自动制作未启用，对白核对等待启动'):'Codex 正在核对对白问题';
 }
 return '';
}

function projectPreviewPlaying(){const video=view.querySelector('#project-preview video');return !!video&&!video.paused&&!video.ended}
function setProjectHTML(html){
 const oldPanel=view.querySelector('#project-preview'),oldVideo=oldPanel?.querySelector('video');
 const oldReview=oldPanel?.querySelector('#av-review'),look=oldPanel?.querySelector('.first-look');
 const playing=oldVideo&&!oldVideo.paused&&!oldVideo.ended;
 if(!oldVideo||(!playing&&!oldVideo.currentTime&&!oldReview?.open&&!look?.querySelector('details')?.open&&!avPlayback)){stopAvPlayback();view.innerHTML=html;previewDeferred=false;return}
 const staging=document.createElement('div');staging.innerHTML=html;
 const newPanel=staging.querySelector('#project-preview'),newVideo=newPanel?.querySelector('video');
 if(!newPanel){stopAvPlayback();oldVideo.pause();view.innerHTML=html;previewDeferred=false;return}
 const same=!!newVideo&&oldVideo.getAttribute('src')===newVideo.getAttribute('src');
 if(!same&&!playing){stopAvPlayback();view.innerHTML=html;previewDeferred=false;return}
 if(same){
  const freshReview=newPanel.querySelector('#av-review'),newLook=newPanel.querySelector('.first-look');
  if(look&&newLook&&look.dataset.asset===newLook.dataset.asset&&look.dataset.check===newLook.dataset.check&&look.dataset.epoch===String(navigationEpoch)){
   newLook.replaceWith(look);
  }
  if(freshReview&&oldReview&&freshReview.dataset.binding===oldReview.dataset.binding&&oldReview.dataset.epoch===String(navigationEpoch)){
   freshReview.replaceWith(oldReview);
  }else stopAvPlayback();
  for(const node of Array.from(oldPanel.childNodes))if(node!==oldVideo)node.remove();
  let after=false;
  for(const node of Array.from(newPanel.childNodes)){
   if(node===newVideo){after=true;continue}
   oldPanel.insertBefore(node,after?null:oldVideo);
  }
  previewDeferred=false;
 }else{
  previewDeferred=true;
  if(!oldPanel.querySelector('#preview-deferred')){
   const notice=document.createElement('p');notice.id='preview-deferred';notice.className='issue';
   notice.textContent='整片预览已有更新，当前视频播放结束或暂停后自动刷新。';oldPanel.appendChild(notice);
  }
 }
 for(const node of Array.from(view.childNodes))if(node!==oldPanel)node.remove();
 let after=false;
 for(const node of Array.from(staging.childNodes)){
  if(node===newPanel){after=true;continue}
  view.insertBefore(node,after?null:oldPanel);
 }
}

function firstLook(p,preview){
 const r=p.release_review;
 if(!preview||historicalPreview(preview,p)||!r?.screening||r.asset_id!==preview.id)return '';
 const s=r.screening;
 const head='<strong>独立试看</strong> <span class="muted">AI 首次看无声抽帧 · 不含剧本与旧评分</span>';
 if(s.state!=='observed')return '<div class="release-notice">'+head+'<p>'+e(s.reason)+'</p></div>';
 const retained=r.cut_check?.retained;
 const choice=s.continue_watching===false?String(s.leave_at)+' 秒想划走':s.continue_watching?'愿意继续看':'观看意愿待核';
 const rows=s.dimensions.map(item=>`<li>
  <strong>${e(item.label)}${item.blocker?(retained?' · 首看疑点已复核':' · 首看疑点待复核'):''}</strong>
  <span>${item.score==null?'待核':e(item.score)+'/10　'+e(item.at)+' 秒'}</span>
  <p>${e(item.evidence)}</p>
  ${item.at==null||!assetAvailable(preview)?'':avRangeButton(Math.max(0,item.at-1),item.at+1,'回看')}</li>`).join('');
 return `<div class="release-notice first-look" data-asset="${e(preview.id)}" data-check="${retained?e(r.cut_check.form.revision):''}">${head}
  <p><b>${e(choice)}</b> · ${e(s.reason)}</p>
  <p>看懂了什么 · ${e(s.understanding)}</p>
  <p>结尾感受 · ${e(s.ending)}</p>
  <p>优先核对 · ${e(s.priority)}</p>
  <details class="preview-issues"><summary>查看八项主观判断和画面证据</summary>
  <span role="status" class="av-feedback">${assetAvailable(preview)?'点击回看可播放该时间点前后各一秒。':'预览暂不可用，以下为已登记记录。'}</span><ol>${rows}</ol>
  <p class="muted">未覆盖的动作、节奏、声音和口型仍需实片核验。无综合分，不作为验收结论。</p>
  </details></div>`;
}

function cutCheckForm(p,preview){
 const review=p?.release_review,check=review?.cut_check,form=check?.form;
 if(!preview||!assetAvailable(preview)||historicalPreview(preview,p)||p.legacy||p.single_run||
    !form||check.retained||review.failed?.length||review.asset_id!==preview.id||
    form.action!=='retain_cut'||form.asset_id!==preview.id||form.script_id!==p.script_id||
    !form.revision||!Object.keys(form.observations||{}).length)return null;
 return form;
}

// Retain only the inspected revision. The server rechecks the film and all evidence.
function openCutCheck(p,revision){
 const preview=p.assets.find(a=>a.kind==='preview'&&a.id===p.release_review?.asset_id);
 const form=cutCheckForm(p,preview),epoch=navigationEpoch;
 const current=()=>!previewDeferred&&epoch===navigationEpoch&&!segment&&project?.id===p.id&&
  cutCheckForm(project,preview)?.revision===revision;
 if(!form||form.revision!==revision||!current())return toast('预览或复核项已变化，请核对当前版本');
 const questions=Object.entries(form.observations);
 pauseOtherMedia();
 showModal(`<h2>实片复核 · 保留原剪</h2>
  <p>请完整看过本版后，逐项填写保留剪辑的依据。只登记本次复核，不重新导出或代替成片验收。</p>
  <div class="cut-check-player">
   <video class="quick-preview" controls playsinline preload="metadata" src="${e(assetURL(preview,p.id))}"></video>
   <span role="status" class="muted">全片 ${avTime(form.duration)} · 可回看填写时码前后各一秒</span>
  </div>
  ${questions.map(([key,q],i)=>{
   const concern=p.release_review.screening?.dimensions?.find(item=>'screening:'+item.key===key);
   return `<fieldset class="cut-question"><legend>${i+1}. ${e(q.label)}</legend>
    ${concern?`<p>首看记录 · ${e(concern.evidence)}</p>`:''}
    <div>${q.at==null?`<label>时码（秒）<input type="number" min="0" step="any" required></label>`:`<span>首看时码 · ${avTime(q.at)}</span>`}
     <button type="button" class="button secondary" data-replay>回看</button></div>
    <label>画面与声音依据<textarea required minlength="3" maxlength="800" placeholder="写下此处实际看到、听到的细节，以及保留这个剪点的理由。"></textarea></label>
   </fieldset>`;
  }).join('')}
  <div class="modal-actions"><button type="button" class="button secondary" data-cancel>取消</button>
  <button type="button" class="button" data-submit>记录复核并保留原剪</button></div>`,async()=>{
   if(!current())throw Error('预览已变化，请重新打开本版复核表');
   const observations={};
   for(const [i,[key,q]] of questions.entries()){
    const at=timeAt(i),input=rows[i].querySelector('textarea');
    if(at===null||!input.reportValidity())return false;
    observations[key]={...q,at,evidence:input.value.trim()};
   }
   const result=await api(assetURL({id:preview.id},p.id)+'/av-review',{...form,observations});
   if(current()){
    await openProject(p.id,'review');
    toast(result.note);
   }
  });
 const rows=modalBody.querySelectorAll('.cut-question');
 const video=modalBody.querySelector('video'),status=modalBody.querySelector('[role=status]');
 function timeAt(i){
  const input=rows[i].querySelector('input');
  if(!input)return questions[i][1].at;
  input.setCustomValidity(input.valueAsNumber>=form.duration?'时码必须小于全片时长':'');
  return input.reportValidity()?input.valueAsNumber:null;
 }
 rows.forEach((row,i)=>{
  const button=row.querySelector('[data-replay]');
  button.onclick=()=>{
   const at=timeAt(i);
   if(at!==null)replayRange(video,Math.max(0,at-1),at+1,button,status,current);
  };
 });
 modal.addEventListener('close',()=>{
  if(avPlayback?.video===video)stopAvPlayback();
  video.pause();
 },{once:true});
}

function releaseNotice(p,preview){
 const r=p.release_review;
 if(!preview||historicalPreview(preview,p)||!r||r.asset_id!==preview.id)return '';
 const details=[['failed','未通过'],['pending','待核']].map(([key,lead])=>{
  const items=r[key]||[];
  if(!items.length)return '';
  const links=items.map(name=>{
   const number=/^第 (\d+) 段(?:剪辑|整段)$/.exec(name);
   const target=number&&p.segments?.find(s=>s.position===Number(number[1]));
   if(target)return `<button type="button" data-review-segment="${e(target.id)}" data-preview="${e(preview.id)}" title="查看本段审查记录">${e(name)} ${icon('chevron-right',13)}</button>`;
   const section=['视听审查','完整画面、对白与声音','视听检查范围'].includes(name)&&assetAvailable(preview)?'av':
     name.startsWith('首看疑点待复核')&&r.screening?.state==='observed'?'first':'';
   if(section)return `<button type="button" data-review-section="${section}" data-preview="${e(preview.id)}">${e(name)} ${icon('chevron-right',13)}</button>`;
   const shot=name.split(' ',1)[0];
   if(!cutSegment(p,shot,preview.id))return `<span>${e(name)}</span>`;
   return `<button type="button" data-review-shot="${e(shot)}" data-preview="${e(preview.id)}" title="查看 ${e(shot)} 审查记录">${e(name)} ${icon('chevron-right',13)}</button>`;
  });
  return `<div class="review-group ${key}"><b>${lead}</b><div>${links.slice(0,6).join('')}
   ${links.length>6?`<details><summary>其余 ${links.length-6} 项</summary><div>${links.slice(6).join('')}</div></details>`:''}</div></div>`;
 }).join('');
 const check=r.cut_check,form=cutCheckForm(p,preview);
 const recheck=check?.retained?
  `<details><summary>查看保留原剪的实片依据</summary>${Object.values(check.form.observations).map(item=>
    `<p>${e(item.label.replace('首看疑点待复核','首看复核'))} · ${avTime(item.at)} · ${e(item.evidence)}</p>`).join('')}</details>`:
  form?`<p>看完本版实片并决定保留原剪后，可逐项填写复核依据。</p>
   <button type="button" class="button secondary" data-cut-check="${e(form.revision)}">填写原剪复核表 · ${Object.keys(form.observations).length} 项</button>`:'';
 return `<div class="release-notice ${r.state==='failed'?'review-failed':''}" role="status">
  <strong>${e(r.cut_label)} · ${e(r.label)}</strong>${details}${recheck}</div>`;
}

function scoreLabel(preview){
 const delivery=preview?.delivery;
 if(!delivery?.verified)return '';
 switch(delivery.score_status){
  case 'none': return '本版未加入独立配乐';
  case 'outside': return '所选片段没有配乐入点或延续';
  case 'muted': return '本版独立配乐音量为零';
  case 'external': return '本版使用外部混音';
  case 'mixed': return '本版已混入独立配乐';
  default: return '';
 }
}

function projectPreviewHTML(p){
 const previews=p.assets.filter(a=>a.kind==='preview');
 const preview=previews.find(a=>!historicalPreview(a,p))||previews[0];
 const review=p.release_review;
 const playable=preview&&assetAvailable(preview);
 const historical=preview&&historicalPreview(preview,p);
 const verifiedLink=preview&&!historical&&review?.asset_id===preview.id;
 const summary=verifiedLink?(review.failed||[]).slice(0,3).join('、'):'';
 return `<section class="panel" id="project-preview">
  <div class="panel-title"><h2>整片预览</h2>
   ${preview?`<button type="button" class="text-btn to-review" data-tab="review">查看审查 ${icon('chevron-right',15)}</button>
   ${playable?`<a href="${e(assetURL(preview))}" class="text-btn full-preview" target="_blank" rel="noopener">单独播放 ${icon('video',16)}</a>`:''}`:''}
  </div>
  ${playable?`<video class="film" controls playsinline preload="metadata" src="${e(assetURL(preview))}"></video>`:
   `<div class="film-empty">${icon('film',36)} ${!preview?'剪辑后在这里播放':preview.file_present===null?'预览文件状态待核实':'预览文件缺失，需核对'}</div>`}
  ${preview?`<div class="review-summary">
   ${badge(historical?'历史版本':verifiedLink?review.label:'待视听核验',verifiedLink?stateTone({...p,paused:false}):'warn')}
   <span>${e(summary|| (historical?'当前预览待更新':verifiedLink?review.cut_label:'仅供预览'))}</span>
   ${scoreLabel(preview)?`<span>${scoreLabel(preview)}</span>`:''}
  </div>`:''}
  <div class="review-tools">${releaseNotice(p,preview)}
  ${preview?`
  ${previewNotificationStatus(p,preview)?`<p class="muted">${e(previewNotificationStatus(p,preview))}</p>`:''}
  ${firstLook(p,preview)}
  ${playable?`${avPanel(p,preview)}<details class="preview-issues" id="preview-cuts" data-asset="${e(preview.id)}">
  <summary>逐个检查镜头切换</summary>
  <div class="cut-items">
  <p class="muted">展开后读取预览剪辑清单。</p>
  </div></details>`:''}
  ${previewTimingStatus(p,preview)?`<p class="issue">${e(previewTimingStatus(p,preview))}</p>`:''}
  ${previewVideoReviewStatus(p,preview)?`<p class="issue">${e(previewVideoReviewStatus(p,preview))}</p>`:''}
  ${previewAudioReviewStatus(p,preview)?`<p class="issue">${e(previewAudioReviewStatus(p,preview))}</p>`:''}<details class="preview-issues"><summary>预览文件与登记信息</summary><p class="muted">${e(preview.path)} · 文件登记 ${preview.review==='uninspected'?'待检查':e(preview.review)}
  ${historicalPreview(preview,p)?' · 历史版本（当前预览待更新）':''}</p></details>
  ${previewIssues(p,preview)}
  ${previews.length>1?`<details class="preview-issues">
  <summary>历史整片版本（${previews.length-1}）</summary>
  ${previews.filter(a=>a.id!==preview.id).map(a=>`<p>${assetAvailable(a)?`<a href="${e(assetURL(a,p.id))}" target="_blank" rel="noopener">${e(a.path)}</a>`:`${e(a.path)} · ${a.file_present===null?'文件状态待核实':'文件缺失'}`} · ${e(date(a.created))}</p>`).join('')}</details>`:''}`:
  `<p class="muted">生成整片预览后，在这里检查对白、表演和剪辑。</p>
   ${p.state==='讨论'&&!p.legacy&&!p.single_run?'<button type="button" class="button secondary" data-tab="script">前往剧本</button>':'<button type="button" class="button secondary" data-tab="overview">查看制作进度</button>'}`}</div></section>`;
}
